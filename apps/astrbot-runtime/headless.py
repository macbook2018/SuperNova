"""Headless launcher for the pinned AstrBot engine and its private console ingress."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
from pathlib import Path
from uuid import UUID

from aiohttp import web

PROVIDER = "supernova-persona"


def authenticated_request_id(headers, raw: bytes, key: str) -> str:
    timestamp = headers["X-SuperNova-Timestamp"]
    request_id = str(UUID(headers["X-Request-ID"]))
    if headers["Idempotency-Key"] != request_id or abs(time.time() - int(timestamp)) > 60:
        raise ValueError("invalid_dispatch")
    signed = f"{timestamp}\n{request_id}\n{hashlib.sha256(raw).hexdigest()}".encode("ascii")
    expected = hmac.new(bytes.fromhex(key), signed, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, headers["X-SuperNova-Signature"]):
        raise ValueError("invalid_dispatch")
    return request_id


def console_app(context, credential_path: Path) -> web.Application:
    async def chat(request: web.Request) -> web.Response:
        raw = await request.read()
        credentials = json.loads(credential_path.read_bytes())
        try:
            request_id = authenticated_request_id(request.headers, raw, credentials["ingress_key"])
        except (KeyError, ValueError, TypeError):
            raise web.HTTPUnauthorized() from None
        try:
            payload = json.loads(raw)
            message = payload["message"]
            if set(payload) != {"message"} or not isinstance(message, str) or not message.strip():
                raise ValueError("invalid_message")
        except (KeyError, ValueError, TypeError):
            raise web.HTTPBadRequest() from None
        try:
            # AstrBot forwards this per-call value in x-astrbot-conversation-id.
            # The prefix distinguishes signed console calls from channel conversations.
            result = await context.llm_generate(
                chat_provider_id=PROVIDER,
                prompt=message,
                conversation_id=f"supernova-request/{request_id}",
                request_max_retries=1,
            )
            completion = result.raw_completion
            if completion is None or not result.completion_text:
                raise ValueError("empty_completion")
            extension = getattr(completion, "supernova", {}) or {}
            return web.json_response(
                {
                    "reply": result.completion_text,
                    "request_id": request_id,
                    "citations": extension.get("citations", []),
                }
            )
        except Exception:
            # Never send an upstream error body or credential back to the console.
            raise web.HTTPBadGateway(text="runtime_provider_failed") from None

    async def ready(_request: web.Request) -> web.Response:
        return web.json_response({"ready": True})

    app = web.Application(client_max_size=128 * 1024)
    app.router.add_post("/chat", chat)
    app.router.add_get("/healthz", ready)
    return app


async def main() -> None:
    # The standard launcher fetches Dashboard assets even with dashboard disabled.
    # Initialize the same pinned core without a dashboard or outbound downloads.
    from main import LogBroker, LogManager, check_env, db_helper, logger
    from astrbot.core.core_lifecycle import AstrBotCoreLifecycle

    check_env()
    log_broker = LogBroker()
    LogManager.set_queue_handler(logger, log_broker)
    core = AstrBotCoreLifecycle(log_broker, db_helper)
    await core.initialize()
    if await core.provider_manager.get_provider_by_id(PROVIDER) is None:
        raise RuntimeError("runtime_astrbot_provider_unavailable")
    config = json.loads(Path(os.environ["SUPERNOVA_RUNTIME_CONFIG"]).read_bytes())
    runner = web.AppRunner(
        console_app(core.star_context, Path(config["gateway"]["credential_ref"])), access_log=None
    )
    await runner.setup()
    try:
        await web.TCPSite(runner, "0.0.0.0", 6188).start()
        await core.start()
    finally:
        await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
