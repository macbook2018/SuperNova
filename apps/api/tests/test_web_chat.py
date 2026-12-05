import os
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import jwt
import pytest
from app.main import app
from app.models.billing import BillingPlanEntitlement, BillingUsageEvent, TenantSubscription
from app.models.usage import UsageRecord
from app.web_chat import limits, router
from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from test_customer_inbox import BUDGET, QUESTION, enable
from test_customer_inbox import upstream as upstream_fixture
from test_gateway import client as client_fixture
from test_gateway import create_persona, create_provider, jwt_headers, register

client = client_fixture
upstream = upstream_fixture


@pytest.fixture
def setup_site(client, monkeypatch):
    monkeypatch.setattr(router, "limit", lambda *_: None)
    tenant = register(client)
    persona = create_persona(client, tenant, create_provider(client, tenant)["id"])
    admin = enable(client, tenant)
    body = {"name": "官网客服", "origins": ["www.example.com"], "persona_id": persona["id"]}
    result = client.post("/web-sites", headers=admin, json=body)
    result.raise_for_status()
    assert set(result.json()) == {"name", "origins", "id", "persona_id"}
    return admin, body, "/web-chat/" + result.json()["id"] + "/"


def guest(client, path):
    res = client.post(path + "session")
    res.raise_for_status()
    return {"Authorization": "Bearer " + res.json()["token"]}


def message(text):
    return {"event_id": str(uuid4()), "text": text}


def test_reconnect_context_dedup_handoff_and_scopes(client, setup_site, upstream):
    admin, body, path = setup_site
    second = client.post("/web-sites", headers=admin, json=body).json()["id"]
    other_path = "/web-chat/" + second + "/"
    first, stranger = guest(client, path), guest(client, path)
    other = guest(client, other_path)
    original = message(BUDGET)
    for _ in range(2):
        client.post(path + "messages", headers=first, json=original).raise_for_status()
    changed = client.post(path + "messages", headers=first, json=original | {"text": "另一条"})
    assert changed.status_code == 409

    def latest(h):
        return client.get(path + "history", headers=h).json()

    assert [m["text"] for m in latest(first)["items"]] == [BUDGET, "预算已记下。"]
    assert latest(stranger)["items"] == []
    assert client.get(other_path + "history", headers=first).status_code == 401
    assert client.get(other_path + "history", headers=other).json()["items"] == []
    assert client.get("/inbox/conversations", headers=first).status_code == 401

    client.post(path + "messages", headers=first, json=message(QUESTION)).raise_for_status()
    assert latest(first)["items"][-1]["text"] == "我记得是 3800 元。"
    cid = client.get("/inbox/conversations", headers=admin).json()["items"][0]["id"]
    assert client.post(path + "handoff", headers=first).json()["state"] == "waiting"
    client.post(path + "messages", headers=first, json=message("请联系我")).raise_for_status()
    reply = message("您好，我已接手。")
    endpoint = "/web-sites/conversations/" + cid + "/reply"
    assert client.post(endpoint, headers=admin, json=reply).status_code == 403
    client.post(f"/inbox/conversations/{cid}/claim", headers=admin).raise_for_status()
    for _ in range(2):
        client.post(endpoint, headers=admin, json=reply).raise_for_status()
    after = latest(first)
    assert after["total"] == 6 and after["state"] == "human"
    assert after["items"][-1]["role"] == "human" and after["items"][-1]["text"] == reply["text"]
    assert latest(stranger)["items"] == []
    assert len(upstream) == 2
    with app.state.test_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(UsageRecord)) == 2
        count = (
            select(func.count())
            .select_from(BillingUsageEvent)
            .where(BillingUsageEvent.resource_code == "api_requests")
        )
        assert db.scalar(count) == 2


def test_origins_and_tenant_boundaries(client, setup_site):
    admin, body, path = setup_site
    sid = path.split("/")[2]
    other = jwt_headers(register(client, "web-other@example.com"))
    assert client.get("/web-sites", headers=other).json() == []
    assert client.put("/web-sites/" + sid, headers=other, json=body).status_code == 404
    assert client.post("/web-sites", headers=other, json=body).status_code == 422
    assert (
        "frame-ancestors https://www.example.com"
        in client.get(path).headers["content-security-policy"]
    )
    for origin in [
        "https://*.example.com",
        "https://user@host",
        "https://host/path",
        "https://host;",
    ]:
        assert (
            client.put(
                "/web-sites/" + sid, headers=admin, json=body | {"origins": [origin]}
            ).status_code
            == 422
        )
    client.put("/web-sites/" + sid, headers=admin, json=body | {"origins": []}).raise_for_status()
    assert "frame-ancestors 'none'" in client.get(path).headers["content-security-policy"]
    client.put("/inbox/settings", headers=admin, json={"enabled": False, "retention_days": 7})
    assert client.post(path + "session").status_code == 409


@pytest.mark.parametrize("failure", ["subscription", "quota", "upstream"])
def test_failure_keeps_question_and_accepts_offline_note(client, setup_site, monkeypatch, failure):
    _, _, path = setup_site
    h = guest(client, path)
    if failure == "subscription":
        with app.state.test_session_factory() as db:
            db.execute(delete(TenantSubscription))
            db.commit()
    elif failure == "quota":
        with app.state.test_session_factory() as db:
            db.execute(
                update(BillingPlanEntitlement)
                .where(BillingPlanEntitlement.resource_code == "api_requests")
                .values(included_units=0, hard_limit_units=0)
            )
            db.commit()
    else:

        def unavailable(*_args):
            raise HTTPException(503, {"code": "model_unavailable"})

        monkeypatch.setattr(router.inbox, "generate", unavailable)
    for text in ["需要帮助", "请明天联系"]:
        assert (
            client.post(path + "messages", headers=h, json=message(text)).json()["state"]
            == "waiting"
        )
    assert [m["text"] for m in client.get(path + "history", headers=h).json()["items"]] == [
        "需要帮助",
        "请明天联系",
    ]


@pytest.mark.skipif(not os.environ.get("SUPERNOVA_REDIS_URL"), reason="requires Redis")
def test_atomic_limits_per_visitor_and_site():
    sid = uuid4()
    for v in range(10):
        for _ in range(12):
            limits.limit(sid, "send", str(v))
        with pytest.raises(HTTPException) as exc:
            limits.limit(sid, "send", str(v))
        assert exc.value.status_code == 429
    with pytest.raises(HTTPException):
        limits.limit(sid, "send", "new")
    limits.limit(uuid4(), "send", "new")


def test_guest_can_ask_for_staff_before_first_message(client, setup_site, upstream):
    admin, _, path = setup_site
    headers = guest(client, path)
    for _ in range(2):
        assert client.post(path + "handoff", headers=headers).json()["state"] == "waiting"
    rows = client.get("/inbox/conversations", headers=admin).json()["items"]
    assert len(rows) == 1 and rows[0]["preview"] == "请求人工客服"
    assert client.get(path + "history", headers=headers).json()["total"] == 1
    assert not upstream


def test_expiry_resume_and_erased_retry(client, setup_site, upstream, monkeypatch):
    admin, body, path = setup_site
    client.base_url = "https://testserver"
    client.put("/inbox/settings", headers=admin, json={"enabled": True, "retention_days": 365})
    other_sid = client.post("/web-sites", headers=admin, json=body).json()["id"]
    now = datetime.now(UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now.timestamp(), tz)

    start = client.post(path + "session", headers={"X-Web-Session": "start"})
    start.raise_for_status()
    cookie = start.headers["set-cookie"]
    assert all(flag in cookie for flag in ("HttpOnly", "Secure", "Partitioned", "SameSite=None"))
    first = {"Authorization": "Bearer " + start.json()["token"]}
    resume = {"X-Web-Session": "resume"}
    row = message(BUDGET)
    client.post(path + "messages", headers=first, json=row).raise_for_status()
    real_now = now
    monkeypatch.setattr(router, "datetime", Clock)
    monkeypatch.setattr(jwt.api_jwt, "datetime", Clock)
    now += timedelta(minutes=16)
    assert client.get(path + "history", headers=first).status_code == 401
    renewed = client.post(path + "session", headers=resume)
    renewed.raise_for_status()
    now = real_now
    assert renewed.json()["conversation_id"] == start.json()["conversation_id"]
    h = {"Authorization": "Bearer " + renewed.json()["token"]}
    client.post(path + "messages", headers=h, json=row).raise_for_status()
    assert client.get(path + "history", headers=h).json()["total"] == 2
    assert len(upstream) == 1

    resume_token = client.cookies.get(router.RESUME_COOKIE)
    wrong_use = {"Authorization": "Bearer " + resume_token}
    assert client.get(path + "history", headers=wrong_use).status_code == 401
    wrong_site = resume | {"Cookie": f"{router.RESUME_COOKIE}={resume_token}"}
    assert client.post(f"/web-chat/{other_sid}/session", headers=wrong_site).status_code == 401
    stranger = guest(client, path)
    assert client.get(path + "history", headers=stranger).json()["items"] == []
    cid = client.get("/inbox/conversations", headers=admin).json()["items"][0]["id"]
    client.delete(f"/inbox/conversations/{cid}", headers=admin).raise_for_status()
    retired = client.post(path + "messages", headers=h, json=row)
    assert retired.status_code == 410 and retired.json()["detail"]["code"] == "inbox_content_erased"
    new = message(QUESTION)
    for _ in range(2):
        client.post(path + "messages", headers=h, json=new).raise_for_status()
    assert [m["text"] for m in client.get(path + "history", headers=h).json()["items"]] == [
        QUESTION,
        "没有预算记录。",
    ]
    assert len(upstream) == 2
    with app.state.test_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(UsageRecord)) == 2
        requests = (
            select(func.count())
            .select_from(BillingUsageEvent)
            .where(BillingUsageEvent.resource_code == "api_requests")
        )
        assert db.scalar(requests) == 2
    now += timedelta(days=8)
    assert client.post(path + "session", headers=resume).status_code == 401


def test_legacy_credential_preserves_identity_on_exchange(client, setup_site):
    _, _, path = setup_site
    client.base_url = "https://testserver"
    vid, cid = str(uuid4()), str(uuid4())
    legacy = jwt.encode(
        {
            "iss": "supernova",
            "aud": "web-visitor",
            "sub": vid,
            "cid": cid,
            "sid": path.split("/")[2],
            "exp": datetime.now(UTC) + timedelta(hours=1),
        },
        router.get_settings().jwt_secret,
        algorithm="HS256",
    )
    auth = {"Authorization": "Bearer " + legacy}
    assert client.get(path + "history", headers=auth).status_code == 401
    result = client.post(path + "session", headers=auth | {"X-Web-Session": "migrate"})
    result.raise_for_status()
    resumed = client.post(path + "session", headers={"X-Web-Session": "resume"})
    resumed.raise_for_status()
    assert result.json()["conversation_id"] == resumed.json()["conversation_id"] == cid
    payload = jwt.decode(
        resumed.json()["token"],
        router.get_settings().jwt_secret,
        algorithms=["HS256"],
        audience="web-access",
    )
    assert payload["sub"] == vid and payload["cid"] == cid


def test_legacy_deadline_and_pending_ownership(client, setup_site, upstream, monkeypatch):
    _, _, path = setup_site
    client.base_url = "https://testserver"
    start = datetime.now(UTC)
    now = start

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls.fromtimestamp(now.timestamp(), tz)

    sid = path.split("/")[2]
    vid, cid = str(uuid4()), str(uuid4())

    def legacy_auth(visitor_id, conversation_id, site_id=sid):
        legacy = router.signed_visitor(
            SimpleNamespace(id=site_id),
            visitor_id,
            conversation_id,
            "web-visitor",
            start + timedelta(days=365),
        )
        return {"Authorization": "Bearer " + legacy}

    legacy = legacy_auth(vid, cid)
    others = [
        legacy_auth(str(uuid4()), cid),
        legacy_auth(vid, str(uuid4())),
        legacy_auth(vid, cid, str(uuid4())),
    ]
    migrate = legacy | {"X-Web-Session": "migrate"}
    resumed = {"X-Web-Session": "resume"}
    monkeypatch.setattr(router, "datetime", Clock)
    first = client.post(path + "session", headers=migrate)
    first.raise_for_status()
    cookie = client.cookies.get(router.RESUME_COOKIE)
    initial = jwt.decode(
        cookie, router.get_settings().jwt_secret, algorithms=["HS256"], audience="web-resume"
    )
    assert initial["exp"] == int((start + timedelta(days=7)).timestamp())
    # First tab loses confirmation. The second tab recovers its old-format
    # pending event against the first tab's cookie without a new identity.
    pending = message(BUDGET)
    for headers in (legacy, *others):
        check = client.post(path + "session", headers=resumed | headers)
        check.raise_for_status()
        assert check.json()["legacy_pending_matches"] is (headers == legacy)
    for result in (first, client.post(path + "session", headers=resumed | legacy)):
        auth = {"Authorization": "Bearer " + result.json()["token"]}
        client.post(path + "messages", headers=auth, json=pending).raise_for_status()
    assert client.get(path + "history", headers=auth).json()["total"] == 2
    assert len(upstream) == 1
    with app.state.test_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(UsageRecord)) == 1
        events = (
            select(func.count())
            .select_from(BillingUsageEvent)
            .where(BillingUsageEvent.resource_code == "api_requests")
        )
        assert db.scalar(events) == 1

    monkeypatch.setattr(jwt.api_jwt, "datetime", Clock)
    now = start + timedelta(days=6)
    client.post(path + "session", headers=migrate).raise_for_status()
    assert client.cookies.get(router.RESUME_COOKIE) == cookie
    client.post(path + "session", headers=resumed).raise_for_status()
    now = start + timedelta(days=7, seconds=2)
    assert client.post(path + "session", headers=resumed).status_code == 401
    denied = client.post(path + "session", headers=migrate)
    assert denied.status_code == 401 and "set-cookie" not in denied.headers
