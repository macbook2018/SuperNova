from uuid import UUID, uuid4

import pytest
from app.api import gateway
from app.core.config import get_settings
from app.main import app
from app.models.billing import BillingUsageEvent
from app.models.bot_runtime import BotInstance
from app.models.channel import ChannelAccount
from app.models.usage import ChannelChatReceipt, UsageRecord
from app.runtime.security import issue_runtime_token
from sqlalchemy import func, select
from test_gateway import (
    FakeClient,
    FakeResponse,
    create_api_key,
    create_persona,
    create_provider,
    jwt_headers,
    register,
)
from test_gateway import client as gateway_client

client = gateway_client


@pytest.fixture
def owner_and_persona(client, monkeypatch):
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "choices": [{"message": {"role": "assistant", "content": "渠道测试回复"}}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    return owner, persona


def bind(client, owner, persona, login, **settings):
    admin = jwt_headers(owner)
    key = client.post("/api-keys", headers=admin, json={"name": login}).json()
    response = client.post(
        "/channel-accounts",
        headers=admin,
        json={
            "name": login,
            "platform": "wechat",
            "mode": "wextool",
            "account_wxid": login,
            "persona_id": persona["id"],
            "api_key_id": key["api_key"]["id"],
            **settings,
        },
    )
    assert response.status_code == 201, response.text
    account = response.json()
    start = client.post(f"/channel-accounts/{account['id']}/start", headers=admin)
    assert start.status_code == 200, start.text
    return account, {"Authorization": f"Bearer {key['secret']}"}


def message(login, user="wxid_peer", sender="wxid_peer", text="你好", **extra):
    return {
        "model": "customer-support",
        "account_wxid": login,
        "user": user,
        "sender_profile": {"wxid": sender},
        "messages": [{"role": "user", "content": text}],
        **extra,
    }


def test_separate_logins_session_boundary_and_delivery_replays(client, owner_and_persona):
    owner, persona = owner_and_persona
    sources = []
    account_ids = []
    for login in ("wxid_first", "wxid_second"):
        account, headers = bind(client, owner, persona, login)
        sources.append(account["source_account_id"])
        account_ids.append(account["id"])
        models = client.get("/v1/models", headers=headers)
        assert models.headers["X-SuperNova-Channel-Account-ID"] == account["id"]
        assert [entry["id"] for entry in models.json()["data"]] == [persona["slug"]]
        headers["Idempotency-Key"] = "same-client-event-number"
        body = message(login)
        response = client.post("/v1/chat/completions", headers=headers, json=body)
        assert response.status_code == 200, response.text
        replay = client.post("/v1/chat/completions", headers=headers, json=body)
        assert replay.status_code == 200 and replay.json() == response.json()
        silent = client.post(
            "/v1/chat/completions", json=body, headers={**headers, "X-SuperNova-No-Reply": "1"}
        )
        assert silent.status_code == 204 and not silent.content
        conflict = client.post(
            "/v1/chat/completions", headers=headers, json=message(login, sender="wxid_changed")
        )
        assert conflict.status_code == 409
    assert len(set(sources)) == len(FakeClient.calls) == 2
    other_tenant = register(client, "usage-other-tenant@example.com")
    for account_id in account_ids:
        params = {"channel_account_id": account_id}
        usage = client.get("/usage/records", headers=jwt_headers(owner), params=params)
        assert usage.status_code == 200
        assert [row["channel_account_id"] for row in usage.json()] == [account_id]
        other = client.get("/usage/records", headers=jwt_headers(other_tenant), params=params)
        assert other.status_code == 200 and other.json() == []
        summary = client.get("/usage/summary", headers=jwt_headers(owner), params=params).json()
        assert summary["channel_account_id"] == account_id
        assert summary["all_time"]["chat_requests"] == 1
        assert summary["all_time"]["audio_transcriptions"] == 0
        assert summary["current_month"]["requests"] == 1
        other_summary = client.get(
            "/usage/summary", headers=jwt_headers(other_tenant), params=params
        )
        assert other_summary.json()["all_time"]["requests"] == 0
    with app.state.test_session_factory() as db:
        records = db.scalars(select(UsageRecord)).all()
        assert len(records) == len({r.channel_session_id for r in records}) == 2
        assert all(r.channel_account_id is not None for r in records)
        accounts = db.scalars(select(ChannelAccount)).all()
        assert [(a.received_count, a.sent_count, a.failed_count) for a in accounts] == [
            (1, 1, 0)
        ] * 2
        assert (
            db.scalar(
                select(func.count())
                .select_from(BillingUsageEvent)
                .where(BillingUsageEvent.resource_code == "api_requests")
            )
            == 2
        )


def test_runtime_and_direct_channel_keep_distinct_routes_and_usage(
    client,
    owner_and_persona,
    monkeypatch,
):
    owner, direct = owner_and_persona
    admin = jwt_headers(owner)
    channel, direct_headers = bind(client, owner, direct, "wxid_login")
    hosted = create_persona(client, owner, direct["provider_id"], slug="runtime-persona")
    created = client.post(
        "/bot-instances",
        headers=admin,
        json={
            "name": "运行时联调",
            "persona_id": hosted["id"],
        },
    )
    assert created.status_code == 201, created.text
    bot_id = UUID(created.json()["id"])
    monkeypatch.setattr(get_settings(), "runtime_jwt_secret", "runtime-integration-test-" * 2)
    with app.state.test_session_factory() as db:
        bot = db.get(BotInstance, bot_id)
        bot.desired_state = bot.actual_state = "running"
        token = issue_runtime_token(db, bot, "chat.completions")
        db.commit()

    public = "/v1/chat/completions"
    internal = "/internal/runtime/v1/chat/completions"
    event_id = str(uuid4())
    direct_headers["Idempotency-Key"] = event_id
    runtime_headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": event_id}
    direct_body = message("wxid_login")
    # The runtime resolves its own Persona even when the caller names the direct channel's.
    runtime_body = {"model": direct["slug"], "messages": direct_body["messages"]}
    assert client.post(public, headers=runtime_headers, json=direct_body).status_code == 401
    assert client.post(internal, headers=direct_headers, json=runtime_body).status_code == 401
    for route, headers, body, persona in (
        (public, direct_headers, direct_body, direct),
        (internal, runtime_headers, runtime_body, hosted),
    ):
        first = client.post(route, headers=headers, json=body)
        assert first.status_code == 200, first.text
        assert first.json()["model"] == persona["slug"]
        replay = client.post(route, headers=headers, json=body)
        assert replay.status_code == 200 and replay.json() == first.json()
    assert len(FakeClient.calls) == 2
    with app.state.test_session_factory() as db:
        records = db.scalars(select(UsageRecord)).all()
        assert len(records) == 2
        assert {
            (r.persona_id, r.bot_instance_id, r.channel_account_id, r.api_key_id) for r in records
        } == {
            (UUID(direct["id"]), None, UUID(channel["id"]), UUID(channel["api_key_id"])),
            (UUID(hosted["id"]), bot_id, None, None),
        }
        assert db.scalar(select(func.count()).select_from(ChannelChatReceipt)) == 1
        assert set(
            db.scalars(
                select(BillingUsageEvent.source_usage_record_id).where(
                    BillingUsageEvent.resource_code == "api_requests"
                )
            )
        ) == {r.id for r in records}
    client.patch(
        f"/personas/{direct['id']}", headers=admin, json={"enabled": False}
    ).raise_for_status()
    stopped = client.post(public, headers=direct_headers, json=direct_body)
    assert stopped.status_code == 403 and stopped.json()["error"]["code"] == "model_disabled"
    assert len(FakeClient.calls) == 2


def test_group_rules_use_native_metadata_and_real_speaker(client, owner_and_persona):
    owner, persona = owner_and_persona
    group = "g@chatroom"
    group_rule = {
        "enabled": True,
        "require_at": True,
        "keywords": ["订单"],
        "allowlist": ["member_a", "member_b"],
        "prevent_self_reply": True,
    }
    account, headers = bind(client, owner, persona, "wxid_self", group_rules={group: group_rule})
    headers["X-SuperNova-No-Reply"] = "1"
    for sender in ("member_a", "member_b"):
        permitted = client.post(
            "/v1/chat/completions",
            headers=headers,
            json=message("wxid_self", group, sender, "订单", mentioned_self=True),
        )
        assert permitted.status_code == 200, permitted.text
    filters = [
        ("member_a", "订单 @客服", {}, "channel_mention_unavailable"),
        ("member_a", "订单", {"mentioned_self": False}, "channel_no_at"),
        ("member_c", "订单", {"mentioned_self": True}, "channel_sender_filtered"),
        ("member_a", "其他", {"mentioned_self": True}, "channel_keyword_filtered"),
        ("wxid_self", "订单", {"mentioned_self": True}, "channel_self_message"),
    ]
    for index, (sender, text, extra, reason) in enumerate(filters):
        body = message("wxid_self", group, sender, text, **extra)
        for _attempt in range(2):
            denied = client.post(
                "/v1/chat/completions",
                json=body,
                headers={**headers, "Idempotency-Key": f"filtered-{index}"},
            )
            assert denied.status_code == 204 and not denied.content
            assert denied.headers["X-SuperNova-Channel-Result"] == reason
    with app.state.test_session_factory() as db:
        assert len(FakeClient.calls) == 2
        assert db.scalar(select(func.count(func.distinct(UsageRecord.channel_session_id)))) == 1
        assert db.scalar(select(func.count()).select_from(ChannelChatReceipt)) == 7
        channel = db.get(ChannelAccount, UUID(account["id"]))
        assert (channel.received_count, channel.sent_count) == (7, 2)


def test_bound_key_cannot_bypass_mode_identity_or_persona(client, owner_and_persona):
    owner, persona = owner_and_persona
    account, headers = bind(client, owner, persona, "wxid_self")
    admin = jwt_headers(owner)
    endpoint = "/v1/chat/completions"
    for body, code in [
        (message("other_login"), "channel_account_mismatch"),
        (message(None), "channel_account_identity_missing"),
        (message("wxid_self", model="another"), "channel_persona_mismatch"),
        (message("wxid_self", stream=True), "channel_message_invalid"),
    ]:
        denied = client.post(endpoint, headers=headers, json=body)
        assert denied.status_code in (403, 422) and denied.json()["error"]["code"] == code
    unbound_key = create_api_key(client, owner)
    unbound = {"Authorization": f"Bearer {unbound_key}"}
    assert "X-SuperNova-Channel-Account-ID" not in client.get("/v1/models", headers=unbound).headers
    assert client.post(endpoint, headers=unbound, json=message("wxid_self")).status_code == 403
    other = register(client, email="other-owner@example.com")
    assert (
        client.post(
            f"/channel-accounts/{account['id']}/stop", headers=jwt_headers(other)
        ).status_code
        == 404
    )
    assert client.post(f"/channel-accounts/{account['id']}/stop", headers=admin).status_code == 200
    stopped = client.post(endpoint, headers=headers, json=message("wxid_self"))
    assert stopped.json()["error"]["code"] == "channel_stopped"
    patch = client.patch(
        f"/channel-accounts/{account['id']}", headers=admin, json={"mode": "astrbot"}
    )
    assert patch.status_code == 200, patch.text
    hosted = client.post(endpoint, headers=headers, json=message("wxid_self"))
    assert hosted.json()["error"]["code"] == "channel_wrong_route"
    assert FakeClient.calls == []


def test_no_stable_id_does_not_merge_identical_messages_and_empty_reply_is_diagnosed(
    client,
    owner_and_persona,
):
    owner, persona = owner_and_persona
    account, headers = bind(client, owner, persona, "wxid_self")
    headers["X-Request-ID"] = "385fa949-03c6-4ffa-a36c-39761708b2b6"
    for _ in range(2):
        response = client.post("/v1/chat/completions", headers=headers, json=message("wxid_self"))
        assert response.status_code == 200
    FakeClient.response = FakeResponse({"choices": []})
    for i in range(2):
        if i == 1:
            client.patch(
                f"/channel-accounts/{account['id']}",
                headers=jwt_headers(owner),
                json={"private_enabled": False},
            ).raise_for_status()
        response = client.post(
            "/v1/chat/completions",
            headers={**headers, "Idempotency-Key": "bad"},
            json=message("wxid_self"),
        )
        assert response.status_code == (502 if i == 0 else 409)
        assert response.json()["error"]["code"] == "channel_empty_reply"
    with app.state.test_session_factory() as db:
        channel = db.get(ChannelAccount, UUID(account["id"]))
        assert (channel.received_count, channel.sent_count, channel.failed_count) == (3, 2, 1)
        assert channel.last_error_code == "channel_empty_reply"
    assert len(FakeClient.calls) == 3
