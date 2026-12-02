"""Authenticate control-plane requests on each bot's private Docker network."""

import hashlib
import hmac
import time
from uuid import UUID

from app.core.config import Settings
from app.models.bot_runtime import BotInstance


def ingress_key(bot: BotInstance, settings: Settings) -> str:
    secret = settings.runtime_jwt_secret
    if not secret or len(secret) < 32:
        raise ValueError("runtime_auth_not_configured")
    binding = f"astrbot-ingress-v1/{bot.tenant_id}/{bot.id}/{bot.persona_id}/{bot.config_version}"
    return hmac.new(secret.encode(), binding.encode(), hashlib.sha256).hexdigest()


def signed_headers(key: str, body: bytes, request_id: UUID) -> dict[str, str]:
    timestamp = str(int(time.time()))
    digest = hashlib.sha256(body).hexdigest()
    data = f"{timestamp}\n{request_id}\n{digest}".encode("ascii")
    signature = hmac.new(bytes.fromhex(key), data, hashlib.sha256).hexdigest()
    return {
        "Content-Type": "application/json",
        "Idempotency-Key": str(request_id),
        "X-Request-ID": str(request_id),
        "X-SuperNova-Timestamp": timestamp,
        "X-SuperNova-Signature": signature,
    }
