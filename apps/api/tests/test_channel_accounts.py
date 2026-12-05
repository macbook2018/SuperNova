from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.api import gateway
from app.main import app
from app.models.channel import ChannelAccount
from app.models.identity import TenantMembership
from app.wecom.worker import deliver_one, sync_one
from sqlalchemy import select
from test_gateway import (
    FakeClient,
    FakeResponse,
    create_persona,
    create_provider,
    jwt_headers,
    register,
)
from test_gateway import client as gateway_client  # noqa: F401
from test_wecom_kf import WeComStub, configure, notify


def _tenant(client, email):
    tenant = register(client, email)
    headers = jwt_headers(tenant)
    persona = create_persona(client, tenant, create_provider(client, tenant)["id"])
    key = client.post("/api-keys", json={"name": "微信专用"}, headers=headers).json()["api_key"]
    return (
        tenant,
        headers,
        {
            "name": "售前",
            "platform": "wechat",
            "mode": "wextool",
            "account_wxid": "wxid_login",
            "persona_id": persona["id"],
            "api_key_id": key["id"],
        },
    )


def test_tenant_scoped_binding_and_member_access(gateway_client):  # noqa: F811
    client = gateway_client
    a, owner, payload = _tenant(client, "owner-a@example.com")
    _, other, other_payload = _tenant(client, "owner-b@example.com")
    path = "/channel-accounts"
    assert (
        client.post(
            path, json={**payload, "api_key_id": other_payload["api_key_id"]}, headers=owner
        ).status_code
        == 404
    )
    assert (
        client.post(
            path, json={**payload, "persona_id": other_payload["persona_id"]}, headers=owner
        ).status_code
        == 404
    )
    created = client.post(path, json=payload, headers=owner)
    assert created.status_code == 201, created.text
    account = created.json()
    assert account["status"] == "stopped" and account["can_manage"]
    assert account["source_account_id"] != account["id"]
    assert client.post(path, json=payload, headers=owner).status_code == 409
    assert (
        client.post(
            path, json={**payload, "account_wxid": "wxid_second"}, headers=owner
        ).status_code
        == 409
    )
    assert client.get(path, headers=other).json() == []
    other_account = client.post(path, json=other_payload, headers=other).json()
    assert other_account["source_account_id"] != account["source_account_id"]
    item = f"{path}/{account['id']}"
    assert client.get(item, headers=owner).json() == account
    assert client.get(item, headers=other).status_code == 404
    assert client.patch(item, json={"name": "bad"}, headers=other).status_code == 404
    assert client.post(f"{item}/start", headers=other).status_code == 404
    assert client.post(f"{item}/start", headers=owner).json()["status"] == "waiting"
    assert client.patch(item, json={"mode": "astrbot"}, headers=owner).status_code == 409
    assert client.patch(item, json={"name": None}, headers=owner).status_code == 422
    assert client.post(f"{item}/reconnect", headers=owner).json()["status"] == "waiting"
    assert client.post(f"{item}/stop", headers=owner).json()["status"] == "stopped"
    assert client.delete(f"/personas/{payload['persona_id']}", headers=owner).status_code == 409
    rules = {
        "room@chatroom": {
            "enabled": True,
            "keywords": ["客服"],
            "allowlist": ["wxid_z"],
            "prevent_self_reply": True,
            "require_at": True,
        }
    }
    patched = client.patch(
        item,
        json={"group_rules": rules, "private_enabled": False, "mode": "astrbot"},
        headers=owner,
    ).json()
    assert patched["group_rules"] == rules
    assert patched["status"] == "unavailable"
    assert client.post(f"{item}/start", headers=owner).json()["detail"]["code"] == (
        "astrbot_adapter_unavailable"
    )
    with app.state.test_session_factory() as db:
        membership = db.scalar(
            select(TenantMembership).where(TenantMembership.tenant_id == UUID(a["tenant"]["id"]))
        )
        membership.role = "member"
        db.commit()
    assert client.get(path, headers=owner).json()[0]["can_manage"] is False
    assert client.get(item, headers=owner).json()["can_manage"] is False
    assert client.patch(item, json={"mode": "wextool"}, headers=owner).status_code == 403
    assert client.post(path, json=payload, headers=owner).status_code == 403


def test_key_rotation_replacement_and_official_key_secrecy(gateway_client):  # noqa: F811
    client = gateway_client
    _, owner, payload = _tenant(client, "rotation@example.com")
    path = "/channel-accounts"
    account = client.post(path, json=payload, headers=owner).json()
    item = f"{path}/{account['id']}"
    old_id = account["api_key_id"]
    rotated = client.post(f"/api-keys/{old_id}/rotate", headers=owner)
    assert rotated.status_code == 200, rotated.text
    new_id = rotated.json()["api_key"]["id"]
    assert client.get(path, headers=owner).json()[0]["api_key_id"] == new_id
    second_key = client.post("/api-keys", json={"name": "新密钥"}, headers=owner).json()["api_key"]
    assert (
        client.patch(item, json={"api_key_id": second_key["id"]}, headers=owner).status_code == 200
    )
    visible = client.get("/api-keys", headers=owner).json()
    assert {k["id"] for k in visible if k["status"] == "revoked"} == {old_id, new_id}
    official = {**payload, "platform": "wecom_kf", "mode": "official", "account_wxid": "wk123"}
    del official["api_key_id"]
    result = client.post(path, json=official, headers=owner)
    assert result.status_code == 201, result.text
    assert "secret" not in result.text
    hidden_id = result.json()["api_key_id"]
    assert all(k["id"] != hidden_id for k in client.get("/api-keys", headers=owner).json())
    assert client.post(f"/api-keys/{hidden_id}/rotate", headers=owner).status_code == 403
    assert client.delete(f"/api-keys/{hidden_id}", headers=owner).status_code == 403
    response = client.patch(
        f"{path}/{result.json()['id']}", json={"group_rules": {"room@chatroom": {}}}, headers=owner
    )
    assert response.status_code == 422


def test_reconnect_and_restart_require_a_new_reply(gateway_client, monkeypatch):  # noqa: F811
    client = gateway_client
    _, owner, payload = _tenant(client, "reconnect@example.com")
    channel = client.post("/channel-accounts", headers=owner, json=payload).json()
    path = f"/channel-accounts/{channel['id']}"
    key = client.post(f"/api-keys/{payload['api_key_id']}/rotate", headers=owner).json()
    headers = {"Authorization": f"Bearer {key['secret']}", "X-SuperNova-No-Reply": "1"}
    body = {
        "model": channel["persona_slug"],
        "account_wxid": payload["account_wxid"],
        "user": "friend",
        "sender_profile": {"wxid": "friend"},
        "messages": [{"role": "user", "content": "你好"}],
    }
    FakeClient.response = FakeResponse(
        {"choices": [{"message": {"role": "assistant", "content": "你好！"}}]}
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)

    def chat(**changes):
        return client.post("/v1/chat/completions", headers=headers, json={**body, **changes})

    def current():
        return client.get("/channel-accounts", headers=owner).json()[0]

    assert client.post(f"{path}/start", headers=owner).json()["status"] == "waiting"
    assert chat(account_wxid="wrong").status_code == 403
    failed = current()
    assert failed["status"] == "error"
    reset = client.post(f"{path}/reconnect", headers=owner).json()
    assert reset["status"] == "waiting"
    assert reset["last_activity_at"] == failed["last_activity_at"]
    assert reset["last_error_code"] == failed["last_error_code"]
    assert chat(sender_profile={"wxid": payload["account_wxid"]}).status_code == 204
    assert current()["status"] == "waiting"
    assert chat().status_code == 200
    assert current()["status"] == "connected"

    assert client.post(f"{path}/stop", headers=owner).json()["status"] == "stopped"
    assert client.post(f"{path}/start", headers=owner).json()["status"] == "waiting"
    assert chat(sender_profile={"wxid": payload["account_wxid"]}).status_code == 204
    assert current()["status"] == "waiting"
    assert chat().status_code == 200
    assert current()["status"] == "connected"


def test_wecom_reconnect_recovers_queued_and_unsynced_messages(gateway_client):  # noqa: F811
    client = gateway_client
    owner = register(client)
    cid, callback = configure(client, owner)
    now = datetime.now(UTC)
    with app.state.test_session_factory() as db:
        db.get(ChannelAccount, UUID(cid)).started_at = now - timedelta(minutes=5)
        db.commit()
    first = {
        "origin": 3,
        "msgtype": "text",
        "msgid": "first",
        "send_time": int(now.timestamp()) - 120,
        "open_kfid": "wk-service",
        "external_userid": "customer",
        "text": {"content": "first"},
    }
    second = {
        **first,
        "msgid": "second",
        "send_time": int(now.timestamp()) - 60,
        "text": {"content": "second"},
    }
    service = WeComStub(
        [
            {"next_cursor": "first-page", "has_more": 0, "msg_list": [first]},
            {"next_cursor": "second-page", "has_more": 0, "msg_list": [first, second]},
        ]
    )

    def reply(_account, _customer, text, _job, _factory):
        return text

    assert notify(client, callback).status_code == 200
    with app.state.test_session_factory() as db:
        assert sync_one(db, service)
        assert deliver_one(db, service, generate=reply)
    assert client.post(f"/channel-accounts/{cid}/reconnect", headers=jwt_headers(owner)).is_success
    with app.state.test_session_factory() as db:
        assert sync_one(db, service)
        assert service.reads[-1]["cursor"] == "first-page"
        assert "token" not in service.reads[-1]
        for _ in range(3):  # Send the pending reply; generate and send the newly recovered one.
            assert deliver_one(db, service, generate=reply)
        assert not deliver_one(db, service, generate=reply)
        assert [message["text"]["content"] for message in service.sends] == ["first", "second"]
        account = db.get(ChannelAccount, UUID(cid))
        assert (account.received_count, account.sent_count, account.failed_count) == (2, 2, 0)
