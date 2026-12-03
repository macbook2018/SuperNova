from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.bot_runtime import _get_bot
from app.api.deps import CurrentPrincipal, DatabaseSession
from app.billing.entitlements import require_current_subscription
from app.core.config import get_settings
from app.runtime.ingress import ingress_key, signed_headers
from app.schemas.knowledge import PersonaKnowledgeCitation

router = APIRouter(tags=["机器人实例"])


class BotChatRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    message: str = Field(min_length=1, max_length=16000)


class BotChatResponse(BaseModel):
    reply: str = Field(min_length=1)
    request_id: UUID
    citations: list[PersonaKnowledgeCitation]


@router.post("/bot-instances/{bot_id}/chat")
async def chat_with_bot(
    bot_id: UUID,
    payload: BotChatRequest,
    request: Request,
    principal: CurrentPrincipal,
    db: DatabaseSession,
    idempotency_key: Annotated[UUID | None, Header(alias="Idempotency-Key")] = None,
) -> BotChatResponse:
    bot = _get_bot(db, principal, bot_id)
    require_current_subscription(db, principal.tenant.id)
    if bot.desired_state != "running" or bot.actual_state != "running":
        raise HTTPException(409, detail={"code": "runtime_not_ready", "message": "请等待实例启动"})
    try:
        key = ingress_key(bot, get_settings())
    except ValueError:
        raise HTTPException(503, detail={"code": "runtime_auth_not_configured"}) from None
    # The runtime calls back into this API for inference. Return the read-only
    # connection before waiting so concurrent chats cannot exhaust the DB pool.
    db.close()
    request_id = idempotency_key or UUID(request.state.request_id)
    body = payload.model_dump_json().encode()
    url = f"http://supernova-astrbot-{bot_id.hex}:6188/chat"
    try:
        async with httpx.AsyncClient(
            trust_env=False, follow_redirects=False, timeout=httpx.Timeout(120, connect=5)
        ) as client:
            response = await client.post(url, content=body, headers=signed_headers(
                key, body, request_id
            ))
    except httpx.TimeoutException:
        raise HTTPException(504, detail={"code": "runtime_chat_timeout"}) from None
    except httpx.RequestError:
        raise HTTPException(503, detail={"code": "runtime_unavailable"}) from None

    if response.status_code != 200:
        allowed_codes = {402, 409, 422, 429, 503, 504}
        code = response.status_code if response.status_code in allowed_codes else 502
        raise HTTPException(code, detail={"code": "runtime_chat_failed", "message": "实例对话失败"})
    try:
        result = BotChatResponse.model_validate(response.json())
        if result.request_id != request_id:
            raise ValueError("runtime request id mismatch")
        return result
    except ValueError:
        raise HTTPException(502, detail={"code": "runtime_response_invalid"}) from None
