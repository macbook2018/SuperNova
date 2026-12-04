import base64
import hashlib
import struct
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from app.api import gateway
from app.main import app
from app.models.channel import ChannelAccount
from app.models.usage import UsageRecord
from app.models.wecom_kf import WeComBinding, WeComMessage, WeComWake
from app.wecom.protocol import ProviderError
from app.wecom.worker import deliver_one, sync_one
from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from sqlalchemy import func, select
from test_gateway import (
    FakeClient,
    FakeResponse,
    create_persona,
    create_provider,
    jwt_headers,
    register,
)
from test_gateway import (
    client as app_client,  # noqa: F401
)

KEY = bytes(range(32))
CREDS = {
    "corp_id": "ww-example",
    "token": "callbackToken",
    "app_secret": "local-test-secret",
    "encoding_aes_key": base64.b64encode(KEY).decode().rstrip("="),
}


def signed(data, corp="ww-example"):
    plain = b"0123456789abcdef" + struct.pack("!I", len(data)) + data + corp.encode()
    pad = padding.PKCS7(256).padder()
    crypt = Cipher(algorithms.AES(KEY), modes.CBC(KEY[:16])).encryptor()
    cipher = base64.b64encode(
        crypt.update(pad.update(plain) + pad.finalize()) + crypt.finalize()
    ).decode()
    ts = str(int(datetime.now(UTC).timestamp()))
    sig = hashlib.sha1("".join(sorted([CREDS["token"], ts, "xyz", cipher])).encode()).hexdigest()
    return cipher, {"timestamp": ts, "nonce": "xyz", "msg_signature": sig}


def notify(client, path, target="wk-service", token="notification-token", corp="ww-example"):
    inner = (
        f"<xml><ToUserName>ww-example</ToUserName><MsgType>event</MsgType>"
        f"<Event>kf_msg_or_event</Event><OpenKfId>{target}</OpenKfId>"
        f"<Token>{token}</Token></xml>"
    ).encode()
    cipher, params = signed(inner, corp=corp)
    return client.post(path, params=params, content=f"<xml><Encrypt>{cipher}</Encrypt></xml>")


def bind(client, owner, target):
    providers = client.get("/model-providers", headers=jwt_headers(owner)).json()
    provider = providers[0] if providers else create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"], slug=target)
    result = client.post(
        "/channel-accounts",
        headers=jwt_headers(owner),
        json={
            "name": target,
            "platform": "wecom_kf",
            "mode": "official",
            "account_wxid": target,
            "persona_id": persona["id"],
        },
    )
    assert result.status_code == 201, result.text
    return result.json()["id"]


def configure(client, owner, target="wk-service"):
    cid = bind(client, owner, target)
    head = jwt_headers(owner)
    prefix = "/channels/wecom-kf/" + cid
    empty = client.post("/channel-accounts/" + cid + "/start", headers=head)
    assert empty.json()["detail"]["code"] == "wecom_credentials_missing"
    response = client.post(prefix + "/credentials", headers=head, json=CREDS)
    assert response.status_code == 200, response.text
    callback = response.json()["callback_path"]
    if not response.json()["callback_verified"]:
        assert client.post("/channel-accounts/" + cid + "/start", headers=head).status_code == 409
        cipher, params = signed(b"verification-success")
        result = client.get(callback, params={**params, "echostr": cipher})
        assert result.content == b"verification-success"
    assert client.post("/channel-accounts/" + cid + "/start", headers=head).status_code == 200
    return cid, callback


def test_credential_scope_and_shared_callback(app_client):  # noqa: F811
    client = app_client
    owner = register(client)
    cid, callback = configure(client, owner)
    second, shared = configure(client, owner, "wk-second")
    assert shared == callback
    assert notify(client, callback, "wk-second").status_code == 200
    outsider = register(client, "other@example.com")
    third, separate = configure(client, outsider, "wk-other")
    assert separate != callback
    assert notify(client, callback, "wk-other").status_code == 403
    assert notify(client, callback, corp="ww-different").status_code == 403
    assert (
        client.get(f"/channels/wecom-kf/{cid}/setup", headers=jwt_headers(outsider)).status_code
        == 404
    )
    cipher, query = signed(b"hello")
    assert (
        client.get(
            callback, params={**query, "msg_signature": "bad", "echostr": cipher}
        ).status_code
        == 403
    )
    wrong = {**CREDS, "encoding_aes_key": "DO-NOT-ECHO", "more": CREDS["app_secret"]}
    bad = client.post(
        f"/channels/wecom-kf/{cid}/credentials", headers=jwt_headers(owner), json=wrong
    )
    assert (
        bad.status_code == 422
        and "DO-NOT-ECHO" not in bad.text
        and CREDS["app_secret"] not in bad.text
    )
    with app.state.test_session_factory() as db:
        assert CREDS["app_secret"] not in db.get(WeComBinding, UUID(cid)).credentials
        assert db.scalars(select(WeComWake.channel_id)).all() == [UUID(second)]
        assert db.get(WeComBinding, UUID(third)).owner_scope is None


class WeComStub:
    def __init__(self, pages):
        self.pages = iter(pages)
        self.sends = []
        self.reads = []
        self.send_error = None
        self.service_state = 1

    def call(self, config, path, payload):
        assert config.app_secret == CREDS["app_secret"]
        if path == "sync_msg":
            self.reads.append(payload)
            return next(self.pages)
        if path == "service_state/get":
            return {"errcode": 0, "service_state": self.service_state}
        assert path == "send_msg"
        self.sends.append(payload)
        if self.send_error:
            raise self.send_error
        return {"errcode": 0, "msgid": payload["msgid"]}


@pytest.mark.parametrize("crash_after_remote_accept", [True, False])
def test_signed_sync_gateway_retry_once(app_client, monkeypatch, crash_after_remote_accept):  # noqa: F811
    client = app_client
    owner = register(client)
    cid, callback = configure(client, owner)
    first = {
        "origin": 3,
        "msgtype": "text",
        "msgid": "inbound-1",
        "send_time": int(datetime.now(UTC).timestamp()),
        "open_kfid": "wk-service",
        "external_userid": "wm-customer",
        "text": {"content": "你好"},
    }
    pages = [
        {"has_more": 1, "next_cursor": "first", "msg_list": []},
        {
            "has_more": 0,
            "next_cursor": "second",
            "msg_list": [
                first,
                first,
                {**first, "origin": 5},
                {**first, "open_kfid": "wk-other"},
                {**first, "msgid": "prior", "send_time": first["send_time"] - 120},
                {"origin": 4, "msgtype": "event", "event": "malformed"},
            ],
        },
    ]
    service = WeComStub(pages)
    assert notify(client, callback).status_code == 200
    assert notify(client, callback).status_code == 200
    factory = app.state.test_session_factory
    with factory() as db:
        assert db.scalar(select(func.count()).select_from(WeComWake)) == 1
        assert sync_one(db, service)
        assert sync_one(db, service)
        assert service.reads[1]["cursor"] == "first"
        assert db.scalar(select(func.count()).select_from(WeComMessage)) == 1
        job = db.scalar(select(WeComMessage))
        assert "你好" not in job.payload
        FakeClient.calls = []
        FakeClient.response = FakeResponse(
            {
                "choices": [{"message": {"role": "assistant", "content": "您好"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
            }
        )
        monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
        assert deliver_one(db, service, factory)
        assert job.state == "send" and "您好" not in job.payload
        assert len(FakeClient.calls) == 1
        if crash_after_remote_accept:
            # Remote accepted; the worker lost the success response and never committed.
            service.send_error = ProviderError("wecom_95033")
            assert job.attempts == 0
        else:
            service.send_error = ProviderError("wecom_transport_error", True)
            assert deliver_one(db, service, factory)
            assert job.state == "send" and job.attempts == 1
            job.due_at = datetime.now(UTC) - timedelta(seconds=1)
            db.commit()
            service.send_error = None
        assert deliver_one(db, service, factory)
        assert all(msg == service.sends[0] for msg in service.sends)
        assert service.sends[0] == {
            "touser": "wm-customer",
            "open_kfid": "wk-service",
            "msgid": job.id.hex,
            "msgtype": "text",
            "text": {"content": "您好"},
        }
        assert not deliver_one(db, service, factory)
        assert job.state == "accepted" and job.payload is None
        uid = db.scalar(select(UsageRecord))
        assert uid.channel_account_id == UUID(cid) and uid.total_tokens == 5
        assert db.scalar(select(func.count()).select_from(UsageRecord)) == 1
        failures = {
            "msgtype": "event",
            "origin": 4,
            "event": {
                "event_type": "msg_send_fail",
                "fail_type": 10,
                "open_kfid": "wk-service",
                "fail_msgid": job.id.hex,
            },
        }
        service.pages = iter(
            [{"next_cursor": "third", "has_more": 0, "msg_list": [first, failures, failures]}]
        )
        assert notify(client, callback, token="second-notification").status_code == 200
        assert sync_one(db, service)
        account = db.get(ChannelAccount, UUID(cid))
        assert (account.received_count, account.sent_count, account.failed_count) == (1, 0, 1)
        assert account.last_error_code == "wecom_delivery_10"
        assert not deliver_one(db, service, factory)


def test_reconnect_and_expired_notify_token_resume_cursor(app_client):  # noqa: F811
    owner = register(app_client)
    cid, callback = configure(app_client, owner)
    assert notify(app_client, callback).status_code == 200
    now = datetime.now(UTC)
    image = {
        "msgid": "customer-img",
        "msgtype": "image",
        "origin": 3,
        "send_time": int(now.timestamp()),
        "external_userid": "wm-customer",
        "open_kfid": "wk-service",
    }
    service = WeComStub(
        [
            {"next_cursor": "a", "has_more": 0, "msg_list": [image]},
            {"next_cursor": "b", "has_more": 0, "msg_list": []},
        ]
    )
    with app.state.test_session_factory() as db:

        class ExpiredNotice:
            def call(self, config, path, params):
                assert "token" in params
                raise ProviderError("wecom_95007")

        assert sync_one(db, ExpiredNotice())
        wake = db.scalar(select(WeComWake))
        assert wake.attempts == 1 and wake.due_at.replace(tzinfo=UTC) > now
        wake.due_at = now - timedelta(seconds=1)
        db.commit()
        assert sync_one(db, service)
        assert "token" not in service.reads[0]
        account = db.get(ChannelAccount, UUID(cid))
        assert (account.received_count, account.failed_count, account.sent_count) == (1, 1, 0)
        assert account.last_error_code == "wecom_text_required"
        assert not deliver_one(db, service)
        assert db.scalar(select(func.count()).select_from(UsageRecord)) == 0
        assert (
            app_client.post(
                "/channel-accounts/" + cid + "/reconnect", headers=jwt_headers(owner)
            ).status_code
            == 200
        )
        assert sync_one(db, service)
        assert service.reads[1]["cursor"] == "a" and "token" not in service.reads[1]


def test_stop_restart_drops_already_generated_reply(app_client):  # noqa: F811
    owner = register(app_client)
    cid, callback = configure(app_client, owner)
    item = {
        "msgid": "before-stop",
        "msgtype": "text",
        "origin": 3,
        "send_time": int(datetime.now(UTC).timestamp()),
        "external_userid": "wm-customer",
        "open_kfid": "wk-service",
        "text": {"content": "test"},
    }
    service = WeComStub([{"next_cursor": "cursor", "has_more": 0, "msg_list": [item]}])
    assert notify(app_client, callback).status_code == 200
    with app.state.test_session_factory() as db:
        assert sync_one(db, service)
        assert deliver_one(db, service, generate=lambda *_: "original reply")
    for action in ("stop", "start"):
        assert (
            app_client.post(
                f"/channel-accounts/{cid}/{action}", headers=jwt_headers(owner)
            ).status_code
            == 200
        )
    with app.state.test_session_factory() as db:
        assert deliver_one(db, service)
        assert db.scalar(select(WeComMessage.state)) == "stopped"
        assert service.sends == []


def test_rotating_shared_callback_preserves_active_sibling(app_client):  # noqa: F811
    owner = register(app_client)
    first, callback = configure(app_client, owner)
    second, other_callback = configure(app_client, owner, "wk-second")
    assert callback == other_callback
    headers = jwt_headers(owner)
    app_client.post(f"/channel-accounts/{first}/stop", headers=headers).raise_for_status()
    updated = {**CREDS, "token": "newCallbackToken"}
    path = f"/channels/wecom-kf/{first}/credentials"
    assert app_client.post(path, headers=headers, json=updated).status_code == 409
    assert notify(app_client, callback, "wk-second").status_code == 200
    app_client.post(f"/channel-accounts/{second}/stop", headers=headers).raise_for_status()
    result = app_client.post(path, headers=headers, json=updated)
    assert result.status_code == 200 and not result.json()["callback_verified"]
    assert notify(app_client, callback, "wk-second").status_code == 403


def test_two_tenants_cannot_process_the_same_official_kf_account(app_client):  # noqa: F811
    first, callback = configure(app_client, register(app_client))
    second, other_callback = configure(app_client, register(app_client, "second@example.com"))
    record = {
        "msgid": "shared-message-id",
        "msgtype": "text",
        "origin": 3,
        "send_time": int(datetime.now(UTC).timestamp()),
        "external_userid": "customer",
        "open_kfid": "wk-service",
        "text": {"content": "hello"},
    }
    page = {"next_cursor": "next", "has_more": 0, "msg_list": [record]}
    service = WeComStub([page, page])
    with app.state.test_session_factory() as db:
        assert notify(app_client, callback).status_code == 200
        assert sync_one(db, service)
        assert notify(app_client, other_callback).status_code == 200
        assert sync_one(db, service)
        assert db.scalars(select(WeComMessage.channel_id)).all() == [UUID(first)]
        other = db.get(ChannelAccount, UUID(second))
        assert other.received_count == 0
        assert other.last_error_code == "wecom_account_already_bound"


def test_invalid_gateway_input_terminates_only_its_delivery(app_client):  # noqa: F811
    cid, callback = configure(app_client, register(app_client))
    record = {
        "msgid": "input-outside-gateway-limit",
        "msgtype": "text",
        "origin": 3,
        "send_time": int(datetime.now(UTC).timestamp()),
        "external_userid": "customer",
        "open_kfid": "wk-service",
        "text": {"content": "a" * 200_001},
    }
    service = WeComStub([{"next_cursor": "next", "has_more": 0, "msg_list": [record]}])
    assert notify(app_client, callback).status_code == 200
    factory = app.state.test_session_factory
    with factory() as db:
        assert sync_one(db, service)
        assert deliver_one(db, service, factory)
        assert not deliver_one(db, service, factory)
        account = db.get(ChannelAccount, UUID(cid))
        assert (account.received_count, account.failed_count) == (1, 1)
        assert account.last_error_code == "wecom_invalid_inbound_message"
        assert db.scalar(select(WeComMessage)).payload is None
        assert db.scalar(select(func.count()).select_from(UsageRecord)) == 0
