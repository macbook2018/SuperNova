from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from app.api import gateway
from app.core.config import get_settings
from app.inbox import astrbot
from app.main import app
from app.models.billing import BillingUsageEvent
from app.models.identity import TenantMembership
from app.models.inbox import Conversation, ConversationMessage
from app.models.usage import UsageRecord
from sqlalchemy import func, select, update
from test_channel_gateway import bind, message
from test_gateway import (
    FakeClient,
    FakeResponse,
    create_persona,
    create_provider,
    jwt_headers,
    register,
)
from test_gateway import client as client_fixture
from test_metering_postgres import postgres_session_factory as pg_fixture

client = client_fixture
pg_sessions = pg_fixture
BUDGET = "本次预算是 3800 元"
QUESTION = "我刚才说的预算是多少？"


def enable(client, owner, days=30):
    headers = jwt_headers(owner)
    client.put(
        "/inbox/settings", headers=headers, json={"enabled": True, "retention_days": days}
    ).raise_for_status()
    return headers


def account(client, email, login):
    owner = register(client, email)
    persona = create_persona(client, owner, create_provider(client, owner)["id"])
    return owner, persona, bind(client, owner, persona, login)[1]


def send(client, headers, body):
    response = client.post("/v1/chat/completions", headers=headers, json=body)
    response.raise_for_status()
    return response.json()


@pytest.fixture
def upstream(monkeypatch):
    calls = []

    class BudgetModel(FakeClient):
        def post(self, url, headers, json):
            turns = [(m["role"], m["content"]) for m in json["messages"] if m["role"] != "system"]
            calls.append(turns)
            answer = (
                "我记得是 3800 元。"
                if ("user", BUDGET) in turns[:-1]
                else "预算已记下。"
                if turns[-1][1] == BUDGET
                else "没有预算记录。"
            )
            return FakeResponse(
                {
                    "choices": [{"message": {"role": "assistant", "content": answer}}],
                    "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
                }
            )

    monkeypatch.setattr(gateway.httpx, "Client", BudgetModel)
    return calls


def test_budget_two_single_requests_replay_isolation_and_erasure(client, upstream):
    owner, persona, key = account(client, "inbox-a@example.com", "wxid_login")
    other, _, other_key = account(client, "inbox-b@example.com", "wxid_login")
    admin, outsider = enable(client, owner), enable(client, other)
    _, second = bind(client, owner, persona, "wxid_second")
    first = message("wxid_login", text=BUDGET, message_id="wx-msg-1")
    follow = message("wxid_login", text=QUESTION, message_id="wx-msg-2")
    answer = send(client, key, first)
    assert send(client, key, first) == answer
    second_answer = send(client, key, follow)
    assert "3800" in second_answer["choices"][0]["message"]["content"]
    assert upstream[-1] == [("user", BUDGET), ("assistant", "预算已记下。"), ("user", QUESTION)]
    assert send(client, key, follow) == second_answer
    assert len(upstream) == 2
    with app.state.test_session_factory() as db:
        assert db.scalar(select(func.count()).select_from(UsageRecord)) == 2
        assert (
            db.scalar(
                select(func.count())
                .select_from(BillingUsageEvent)
                .where(BillingUsageEvent.resource_code == "api_requests")
            )
            == 2
        )

    for token, login, peer in [
        (key, "wxid_login", "wxid_other"),
        (second, "wxid_second", "wxid_peer"),
        (other_key, "wxid_login", "wxid_peer"),
    ]:
        result = send(client, token, message(login, peer, peer, QUESTION))
        assert "3800" not in result["choices"][0]["message"]["content"]
        assert upstream[-1] == [("user", QUESTION)]
    r = client.get("/inbox/conversations", headers=admin, params={"keyword": "3800"}).json()
    assert r["total"] == 1 and r["items"][0]["unread"] == 2
    cid = r["items"][0]["id"]
    url = f"/inbox/conversations/{cid}"
    saved = client.get(url + "/messages", headers=admin).json()
    assert [v["delivery"] for v in saved["items"]] == ["received", "gateway_returned"] * 2
    assert client.get(url + "/messages", headers=outsider).status_code == 404
    assert client.delete(url, headers=outsider).status_code == 404
    # The client echoes its existing history; only the new turn is inserted.
    echoed = first | {
        "message_id": "wx-msg-3",
        "messages": [
            {"role": "user", "content": BUDGET},
            {"role": "assistant", "content": "预算已记下。"},
            {"role": "user", "content": QUESTION},
        ],
    }
    send(client, key, echoed)
    assert upstream[-1].count(("user", BUDGET)) == 1
    assert client.get(url + "/messages", headers=admin).json()["total"] == 6
    client.delete(url, headers=admin).raise_for_status()
    assert client.get(url + "/messages", headers=admin).status_code == 404
    retired = client.post("/v1/chat/completions", headers=key, json=follow)
    assert retired.status_code == 410
    assert (
        "3800"
        not in send(client, key, echoed | {"message_id": "wx-msg-4"})["choices"][0]["message"][
            "content"
        ]
    )
    assert upstream[-1] == [("user", QUESTION)]


def test_activation_expiry_groups_duplicate_text_and_budget(client, upstream):
    owner, persona, key = account(client, "group@example.com", "wxid_self")
    send(client, key, message("wxid_self", text="before-opt-in"))
    assert client.get("/inbox/conversations", headers=jwt_headers(owner)).json()["total"] == 0
    admin = enable(client, owner, 1)
    for speaker in ("wxid_a", "wxid_b", "wxid_b"):
        send(client, key, message("wxid_self", "qa@chatroom", speaker, "同一句"))
    row = client.get("/inbox/conversations", headers=admin, params={"kind": "group"}).json()[
        "items"
    ][0]
    url = f"/inbox/conversations/{row['id']}/messages"
    data = client.get(url, headers=admin, params={"page_size": 2, "page": 2}).json()
    assert data["total"] == 6 and data["items"][0]["sender_id"] == "wxid_b"
    assert client.get(url, headers=admin).json()["items"][0]["sender_id"] == "wxid_a"
    assert len(upstream[-1]) == 5
    with app.state.test_session_factory() as db:
        db.execute(
            update(ConversationMessage).values(created_at=datetime.now(UTC) - timedelta(days=2))
        )
        db.commit()
    assert client.get(url, headers=admin).json()["items"] == []
    send(client, key, message("wxid_self", "qa@chatroom", "wxid_b", QUESTION))
    assert upstream[-1] == [("user", QUESTION)]
    # Increasing retention cannot revive old messages.
    enable(client, owner, 30)
    assert client.get(url, headers=admin).json()["total"] == 2
    client.patch(
        "/personas/" + persona["id"], headers=admin, json={"model_context_window": 1024}
    ).raise_for_status()
    send(client, key, message("wxid_self", "qa@chatroom", "wxid_b", QUESTION))
    assert upstream[-1] == [("user", QUESTION)]


def test_web_release_is_fenced_by_handoff_claim_and_close(client):
    owner = register(client)
    admin = enable(client, owner)
    site = {"platform": "web", "source_id": str(uuid4()), "name": "官网"}

    def token(site):
        res = client.post("/inbox/sources", headers=admin, json=site)
        res.raise_for_status()
        return {"Authorization": "Bearer " + res.json()["secret"]}

    port, other = token(site), token(site | {"source_id": str(uuid4())})
    path = "/inbox/channel/messages"
    inbound = {
        "external_id": "visitor",
        "kind": "private",
        "role": "customer",
        "text": BUDGET,
        "sender_id": "visitor",
        "event_id": "e1",
    }
    row = client.post(path, headers=port, json=inbound).json()
    assert client.post(path, headers=port, json=inbound).json() == row
    assert client.post(path, headers=port, json=inbound | {"text": "变更"}).status_code == 409

    def reply(i, event):
        return {
            "external_id": "visitor",
            "kind": "private",
            "role": "assistant",
            "text": "回复内容",
            "sender_id": "bot",
            "event_id": event,
            "reply_to": i,
        }

    queued = client.post(path, headers=port, json=reply(row["id"], "a1")).json()
    release = path + "/" + queued["id"] + "/release"
    url = "/inbox/conversations/" + row["conversation_id"]
    assert client.post(release, headers=other).status_code == 404
    client.post(
        "/inbox/channel/conversations/" + row["conversation_id"] + "/handoff", headers=port
    ).raise_for_status()
    client.post(url + "/claim", headers=admin).raise_for_status()
    assert client.post(release, headers=port).status_code == 409
    human = inbound | {"event_id": "operator-1", "role": "human", "sender_id": "客服小林"}
    client.post(path, headers=port, json=human).raise_for_status()
    client.post(url + "/close", headers=admin).raise_for_status()
    new_turn = client.post(path, headers=port, json=inbound | {"event_id": "e2"}).json()
    assert (
        client.post(path, headers=port, json=reply(row["id"], "late")).json()["delivery"]
        == "suppressed"
    )
    new_reply = client.post(path, headers=port, json=reply(new_turn["id"], "a2")).json()
    visitor_history = "/inbox/channel/conversations/" + row["conversation_id"] + "/messages"
    assert (
        client.get(visitor_history, headers=other, params={"external_id": "visitor"}).status_code
        == 404
    )
    assert (
        client.get(visitor_history, headers=port, params={"external_id": "other"}).status_code
        == 404
    )
    visible = client.get(visitor_history, headers=port, params={"external_id": "visitor"}).json()
    assert all(m["role"] != "assistant" for m in visible["items"])
    new_path = path + "/" + new_reply["id"]
    assert client.post(new_path + "/release", headers=port).json()["text"] == "回复内容"
    client.patch(
        new_path + "/delivery", headers=port, json={"delivery": "accepted"}
    ).raise_for_status()
    messages = client.get(url + "/messages", headers=admin).json()["items"]
    assert [m["delivery"] for m in messages] == [
        "received",
        "suppressed",
        "accepted",
        "received",
        "suppressed",
        "accepted",
    ]
    rotated = token(site)
    assert client.post(path, headers=port, json=inbound).status_code == 401
    assert client.post(path, headers=rotated, json=inbound).status_code == 200
    client.delete(url, headers=admin).raise_for_status()
    assert client.post(path, headers=rotated, json=inbound).status_code == 410
    assert client.post(path, headers=rotated, json=human).status_code == 410
    assert client.get("/inbox/conversations", headers=admin).json()["total"] == 0
    assert (
        client.post(path, headers=rotated, json=inbound | {"event_id": "fresh"}).status_code == 200
    )


def test_postgres_two_agents_race_for_one_claim(pg_sessions):
    from app.inbox.service import change_state, find_conversation
    from app.models.identity import Tenant, User
    from fastapi import HTTPException

    tid, cid, members = uuid4(), uuid4(), [uuid4(), uuid4()]
    with pg_sessions() as db:
        db.add(Tenant(id=tid, name="并发验收"))
        db.add_all(
            [
                User(id=uid, email=f"{uid}@example.com", display_name="坐席", password_hash="test")
                for uid in members
            ]
        )
        db.flush()
        db.add_all([TenantMembership(tenant_id=tid, user_id=uid, role="member") for uid in members])
        db.add(
            Conversation(
                id=cid,
                tenant_id=tid,
                platform="web",
                source_id=uuid4(),
                source_name="站点",
                external_id="visitor",
                kind="private",
                state="waiting",
                updated_at=datetime.now(UTC),
            )
        )
        db.commit()
    barrier = Barrier(2)

    def claim(uid):
        with pg_sessions() as db:
            barrier.wait(timeout=10)
            row = find_conversation(db, tid, cid, lock=True)
            try:
                change_state(db, row, "claim", uid)
                db.commit()
                return 200
            except HTTPException as exc:
                return exc.status_code

    with ThreadPoolExecutor(2) as executor:
        assert sorted(executor.map(claim, members)) == [200, 409]
    with pg_sessions() as db:
        assert db.get(Conversation, cid).assignee_id in members


def test_astrbot_readonly_ownership_and_upstream_mismatch(client, monkeypatch):
    owner, persona, _ = account(client, "astrbot-a@example.com", "wxid_a")
    other = register(client, "astrbot-b@example.com")
    admin = jwt_headers(owner)
    bot = client.post(
        "/bot-instances", headers=admin, json={"name": "归档", "persona_id": persona["id"]}
    ).json()
    iid, tid = bot["id"], owner["tenant"]["id"]
    import json

    cfg = get_settings()
    monkeypatch.setattr(
        cfg,
        "inbox_astrbot_sources_json",
        json.dumps(
            {iid: {"tenant_id": tid, "url": "https://qa.example.test", "credential_ref": "qa"}}
        ),
    )
    monkeypatch.setattr(cfg, "platform_credentials_json", '{"qa":"unit-test-key"}')
    calls = []
    mismatch = False

    def fake(endpoint, path, **params):
        assert endpoint[0] == "https://qa.example.test"
        calls.append((path, params))
        pair = {"cid": "abc", "user_id": "adapter:FriendMessage:peer"}
        if not path:
            return {"conversations": [pair], "pagination": {"total": 1}}
        return pair | {
            "cid": "other" if mismatch else "abc",
            "history": json.dumps(
                [
                    {"role": "user", "content": BUDGET},
                    {"role": "assistant", "content": [{"type": "text", "text": "记下了"}]},
                ]
            ),
        }

    monkeypatch.setattr(astrbot, "remote", fake)
    path = f"/inbox/astrbot/{iid}"
    assert client.get(path + "/conversations", headers=jwt_headers(other)).status_code == 404
    assert calls == []
    assert client.get(path + "/conversations", headers=admin).json()["total"] == 1
    params = {"cid": "abc", "user_id": "adapter:FriendMessage:peer"}
    assert (
        client.get(
            path + "/history", headers=admin, params=params | {"user_id": "other"}
        ).status_code
        == 404
    )
    assert calls[-1][0] == ""
    assert (
        client.get(path + "/history", headers=admin, params=params).json()["items"][0]["text"]
        == BUDGET
    )
    assert calls[-1] == ("/abc", {"user_id": params["user_id"]})
    mismatch = True
    assert client.get(path + "/history", headers=admin, params=params).status_code == 404


def test_site_gateway_uses_verified_site_history_and_scoped_key(client, upstream):
    owner, persona, _ = account(client, "web-gateway@example.com", "wxid_service")
    other = register(client, "other-site@example.com")
    admin = enable(client, owner)
    gateway_key = client.post("/api-keys", headers=admin, json={"name": "site-gateway"}).json()[
        "secret"
    ]
    wrong_key = client.post("/api-keys", headers=jwt_headers(other), json={"name": "other"}).json()[
        "secret"
    ]
    site = client.post(
        "/inbox/sources",
        headers=admin,
        json={"platform": "web", "source_id": str(uuid4()), "name": "演示站点"},
    ).json()["secret"]
    adapter = {"Authorization": "Bearer " + site}
    endpoint = "/inbox/channel/messages"
    for i, text in enumerate([BUDGET, QUESTION]):
        inbound = client.post(
            endpoint,
            headers=adapter,
            json={
                "external_id": "abc",
                "kind": "private",
                "role": "customer",
                "sender_id": "abc",
                "text": text,
                "event_id": str(i),
            },
        ).json()
        path = endpoint + "/" + inbound["id"] + "/generate"
        payload = {"model": persona["slug"]}
        assert (
            client.post(
                path, headers=adapter | {"X-SuperNova-API-Key": wrong_key}, json=payload
            ).status_code
            == 403
        )
        response = client.post(
            path, headers=adapter | {"X-SuperNova-API-Key": gateway_key}, json=payload
        )
        response.raise_for_status()
        assert response.json()["delivery"] == "pending" and "text" not in response.json()
        replay = client.post(
            path, headers=adapter | {"X-SuperNova-API-Key": gateway_key}, json=payload
        )
        assert replay.json() == response.json() and len(upstream) == i + 1
        delivery = client.post(
            endpoint + "/" + response.json()["id"] + "/release", headers=adapter
        ).json()
    assert "3800" in delivery["text"] and ("user", BUDGET) in upstream[-1][:-1]


def test_wecom_suppresses_reply_across_worker_phases_and_records_operator(client):
    from app.models.channel import ChannelAccount
    from app.models.inbox import InboxSettings
    from app.models.wecom_kf import WeComMessage
    from app.wecom.worker import _stage_page, deliver_one
    from test_wecom_kf import WeComStub, configure

    owner = register(client)
    cid, _ = configure(client, owner)
    admin = enable(client, owner)
    factory = app.state.test_session_factory
    service = WeComStub([])
    with factory() as db:
        acct = db.get(ChannelAccount, UUID(cid))
        policy = db.get(InboxSettings, UUID(owner["tenant"]["id"]))
        policy.enabled_at = acct.started_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
        now = datetime.now(UTC)
        source = {
            "open_kfid": acct.account_wxid,
            "external_userid": "wm-demo",
            "origin": 3,
            "msgtype": "text",
            "msgid": "w1",
            "send_time": int(now.timestamp()),
            "text": {"content": BUDGET},
        }
        _stage_page(db, acct, [source], now)
        db.commit()
        assert deliver_one(db, service, factory, generate=lambda *_: "已记下预算。")
        job = db.scalar(select(WeComMessage))
        assert job.state == "send"
        conv = db.scalar(select(Conversation))
        client.post(f"/inbox/conversations/{conv.id}/claim", headers=admin).raise_for_status()
        assert deliver_one(db, service, factory)
        assert job.state == "stopped" and service.sends == []
        human = source | {
            "origin": 5,
            "msgid": "human1",
            "send_time": int(datetime.now(UTC).timestamp()) + 1,
            "servicer_userid": "agent-7",
            "text": {"content": "我来帮您确认。"},
        }
        _stage_page(db, acct, [human, human], now)
        db.commit()
        texts = client.get(f"/inbox/conversations/{conv.id}/messages", headers=admin).json()[
            "items"
        ]
        assert [(v["role"], v["delivery"]) for v in texts] == [
            ("customer", "received"),
            ("assistant", "suppressed"),
            ("human", "accepted"),
        ]
        assert texts[-1]["sender_id"] == "agent-7"


def test_wecom_handoff_during_generation_and_expired_pending(client):
    from app.models.channel import ChannelAccount
    from app.models.inbox import InboxSettings
    from app.models.wecom_kf import WeComMessage
    from app.wecom.worker import _stage_page, deliver_one
    from test_wecom_kf import WeComStub, configure

    owner = register(client)
    cid, _ = configure(client, owner)
    admin = enable(client, owner)
    factory = app.state.test_session_factory
    with factory() as db:
        account = db.get(ChannelAccount, UUID(cid))
        db.get(InboxSettings, UUID(owner["tenant"]["id"])).enabled_at = account.started_at = (
            datetime.now(UTC) - timedelta(minutes=2)
        )
        now = datetime.now(UTC)
        source = {
            "open_kfid": account.account_wxid,
            "external_userid": "wm-test",
            "origin": 3,
            "msgtype": "text",
            "msgid": "gen",
            "send_time": int(now.timestamp()),
            "text": {"content": QUESTION},
        }
        db.commit()
        _stage_page(db, account, [source], now)
        db.commit()
        conv = db.scalar(select(Conversation))

        def taking_over(*_):
            client.post(f"/inbox/conversations/{conv.id}/handoff", headers=admin).raise_for_status()
            return "已过时的 AI 回复"

        service = WeComStub([])
        assert deliver_one(db, service, factory, generate=taking_over)
        assert db.scalar(select(WeComMessage)).state == "stopped"
        assert not deliver_one(db, service, factory) and not service.sends


def test_request_contains_only_recent_complete_turns(client, upstream):
    owner, _, key = account(client, "trim-turns@example.com", "wxid_a")
    enable(client, owner)
    for n in range(11):
        send(client, key, message("wxid_a", text=f"独立问题 {n}"))
    assert [text for role, text in upstream[-1] if role == "user"] == [
        f"独立问题 {n}" for n in range(2, 11)
    ]


def test_official_wecom_state_checked_immediately_before_send(client):
    from app.models.channel import ChannelAccount
    from app.models.inbox import InboxSettings
    from app.models.wecom_kf import WeComMessage
    from app.wecom.worker import _stage_page, deliver_one
    from test_wecom_kf import WeComStub, configure

    owner = register(client)
    channel_id, _ = configure(client, owner)
    enable(client, owner)
    factory = app.state.test_session_factory
    with factory() as db:
        channel = db.get(ChannelAccount, UUID(channel_id))
        policy = db.get(InboxSettings, UUID(owner["tenant"]["id"]))
        policy.enabled_at = channel.started_at = datetime.now(UTC) - timedelta(minutes=1)
        db.commit()
        now = datetime.now(UTC)
        source = {
            "open_kfid": channel.account_wxid,
            "external_userid": "peer",
            "origin": 3,
            "msgtype": "text",
            "msgid": "official",
            "send_time": int(now.timestamp()),
            "text": {"content": "请帮我核对预算"},
        }
        _stage_page(db, channel, [source], now)
        db.commit()
        remote = WeComStub([])
        assert deliver_one(db, remote, factory, generate=lambda *_: "这是回复")
        # No local handoff occurred; the operator accepted in the official client.
        remote.service_state = 3
        assert deliver_one(db, remote, factory)
        assert remote.sends == [] and db.scalar(select(WeComMessage)).state == "stopped"
        assert db.scalar(select(Conversation)).state == "waiting"
        assert (
            db.scalar(
                select(ConversationMessage.delivery).where(ConversationMessage.role == "assistant")
            )
            == "suppressed"
        )


def test_server_history_reaches_followup_retrieval_before_model(client, upstream, monkeypatch):
    owner, persona, token = account(client, "rag-turns@example.com", "wxid_agent")
    admin = enable(client, owner)
    client.patch(
        "/personas/" + persona["id"],
        headers=admin,
        json={"knowledge_query_mode": "followup_local_v1"},
    ).raise_for_status()
    captures = []

    def retriever(db, *, query, followup=None, **kwargs):
        captures.append((query, followup.query if followup else None, len(upstream)))
        return "", []

    monkeypatch.setattr(gateway, "retrieve_persona_context", retriever)
    send(client, token, message("wxid_agent", text="专业版能退货吗？"))
    send(client, token, message("wxid_agent", text="那运费呢？"))
    assert captures[-1] == ("那运费呢？", "专业版能退货吗？\n那运费呢？", 1)
    assert len(upstream) == 2
