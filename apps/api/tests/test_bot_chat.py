import hashlib
import hmac
import json
from uuid import UUID, uuid4

import httpx
from app.api import bot_chat
from app.core.config import get_settings
from app.db.session import get_db
from app.main import app
from app.models.bot_runtime import BotInstance
from app.runtime.ingress import ingress_key
from fastapi.testclient import TestClient
from test_bot_runtime import client as client  # noqa: PLC0414
from test_bot_runtime import create_bot, create_persona, headers, register


def test_console_chat_uses_owned_runtime_and_signed_request(client: TestClient, monkeypatch):
    owner = register(client, "bot-chat-owner@example.com")
    other = register(client, "bot-chat-other@example.com")
    persona = create_persona(client, owner)
    bot_id = UUID(create_bot(client, owner, persona["id"])["id"])
    path = f"/bot-instances/{bot_id}/chat"
    message = {"message": "hello"}
    assert client.post(path, headers=headers(other), json=message).status_code == 404
    assert client.post(path, headers=headers(owner), json=message).status_code == 409
    monkeypatch.setattr(get_settings(), "runtime_jwt_secret", "x" * 32)
    sessions = app.dependency_overrides[get_db]()
    with next(sessions) as db:
        row = db.get(BotInstance, bot_id)
        row.desired_state = row.actual_state = "running"
        key = ingress_key(row, get_settings())
        db.commit()
    sessions.close()

    request_id = str(uuid4())
    seen = []

    def verify(req: httpx.Request):
        assert str(req.url) == f"http://supernova-astrbot-{bot_id.hex}:6188/chat"
        assert "Authorization" not in req.headers
        assert json.loads(req.content) == message
        assert req.headers["Idempotency-Key"] == req.headers["X-Request-ID"] == request_id
        stamp = req.headers["X-SuperNova-Timestamp"]
        digest = hashlib.sha256(req.content).hexdigest()
        signed = f"{stamp}\n{request_id}\n{digest}".encode()
        assert req.headers["X-SuperNova-Signature"] == hmac.new(
            bytes.fromhex(key), signed, hashlib.sha256
        ).hexdigest()
        seen.append(req)
        return httpx.Response(200, json={"request_id": request_id, "reply": "hi", "citations": []})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        bot_chat.httpx, "AsyncClient",
        lambda **kw: client_type(transport=httpx.MockTransport(verify), **kw),
    )
    result = client.post(path, headers=headers(owner, request_id), json=message)
    assert result.status_code == 200, result.text
    assert result.json() == {"reply": "hi", "request_id": request_id, "citations": []}
    assert len(seen) == 1
