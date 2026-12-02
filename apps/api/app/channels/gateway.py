"""Authentication, dispatch policy and metadata-only receipts for bound WeChat accounts."""

import hashlib
import json
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.channel import ChannelAccount
from app.models.usage import ChannelChatReceipt
from app.schemas.gateway import ChatCompletionRequest


def channel_error(code: str, message: str, status: int = 403) -> HTTPException:
    return HTTPException(status, detail={"code": code, "message": message})


def enforce_direct_account(account: ChannelAccount) -> None:
    if account.platform != "wechat" or account.mode != "wextool":
        raise channel_error("channel_wrong_route", "此账号未选择 WeXTool 直连")
    if not account.enabled:
        raise channel_error("channel_stopped", "此渠道已停止，请在渠道控制台启用")


def _scope_hash(*parts: str) -> str:
    return hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode()).hexdigest()


def channel_event_key(account: ChannelAccount, stage: str, raw_key: str) -> str:
    return _scope_hash(
        str(account.tenant_id),
        account.platform,
        str(account.source_account_id),
        "event",
        stage,
        raw_key,
    )


def channel_session_key(account: ChannelAccount, user: str) -> str:
    return _scope_hash(
        str(account.tenant_id), account.platform, str(account.source_account_id), "session", user
    )


def filter_reason(account: ChannelAccount, payload: ChatCompletionRequest) -> str | None:
    sender = payload.sender_profile.wxid if payload.sender_profile else None
    group = (payload.user or "").endswith("@chatroom")
    rules = account.group_rules.get(payload.user, {}) if group else {}
    if not (rules.get("enabled") if group else account.private_enabled):
        return "channel_conversation_disabled"
    if rules.get("prevent_self_reply", account.prevent_self_reply):
        if sender is None:
            return "channel_sender_unavailable"
        if sender == account.account_wxid:
            return "channel_self_message"
    if rules.get("require_at") and payload.mentioned_self is not True:
        return "channel_mention_unavailable" if payload.mentioned_self is None else "channel_no_at"
    if rules.get("allowlist") and sender not in rules["allowlist"]:
        return "channel_sender_filtered"
    keywords = rules.get("keywords")
    if keywords:
        content = payload.messages[-1].content
        text = (
            content
            if isinstance(content, str)
            else "\n".join(part.text for part in content if part.type == "text")
        )
        if not any(keyword in text for keyword in keywords):
            return "channel_keyword_filtered"
    return None


def note_channel_error(db: Session, account: ChannelAccount, code: str) -> None:
    # These codes come from server-owned error enums, never raw exceptions or provider bodies.
    now = datetime.now(UTC)
    db.execute(
        update(ChannelAccount)
        .where(ChannelAccount.id == account.id)
        .values(last_error_code=code, last_activity_at=now, last_error_at=now)
    )
    db.commit()


def receive_channel_chat(
    db: Session,
    account: ChannelAccount,
    key: str,
    payload: ChatCompletionRequest,
    session_id: str,
) -> ChannelChatReceipt:
    request_hash = hashlib.sha256(payload.model_dump_json(exclude_none=True).encode()).hexdigest()
    receipt = ChannelChatReceipt(
        id=key,
        channel_account_id=account.id,
        session_id=session_id,
        request_hash=request_hash,
        state="received",
    )
    try:
        with db.begin_nested():
            db.add(receipt)
            db.flush()
    except IntegrityError:
        previous = db.scalar(
            select(ChannelChatReceipt).where(
                ChannelChatReceipt.id == key, ChannelChatReceipt.channel_account_id == account.id
            )
        )
        if previous is None:
            raise
        if previous.request_hash != request_hash:
            raise channel_error(
                "idempotency_key_conflict", "该投递标识已用于其他请求", 409
            ) from None
        if previous.state == "received":
            # The first request may already be doing retrieval or calling the provider.
            # Taking over here could repeat an unacknowledged remote side effect.
            started = previous.created_at
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            if (datetime.now(UTC) - started).total_seconds() >= 300:
                note_channel_error(db, account, "idempotency_outcome_unknown")
                raise channel_error(
                    "idempotency_outcome_unknown", "投递结果待核对，请检查渠道状态", 409
                ) from None
            raise channel_error("idempotency_in_progress", "该投递正在处理中", 409) from None
        return previous
    db.execute(
        update(ChannelAccount)
        .where(ChannelAccount.id == account.id)
        .values(
            received_count=ChannelAccount.received_count + 1, last_activity_at=datetime.now(UTC)
        )
    )
    db.commit()
    return receipt


def finish_channel_chat(
    db: Session, account: ChannelAccount, key: str, state: str, error_code: str | None = None
) -> None:
    changed = db.execute(
        update(ChannelChatReceipt)
        .where(
            ChannelChatReceipt.id == key,
            ChannelChatReceipt.channel_account_id == account.id,
            ChannelChatReceipt.state == "received",
        )
        .values(state=state, error_code=error_code)
    ).rowcount
    if changed:
        fields = {"last_activity_at": datetime.now(UTC)}
        if state == "succeeded":
            fields["sent_count"] = ChannelAccount.sent_count + 1
            fields["last_success_at"] = fields["last_activity_at"]
        if state == "failed":
            fields["failed_count"] = ChannelAccount.failed_count + 1
        if error_code and (state == "failed" or error_code.endswith("_unavailable")):
            fields["last_error_code"] = error_code
            fields["last_error_at"] = fields["last_activity_at"]
        db.execute(update(ChannelAccount).where(ChannelAccount.id == account.id).values(**fields))
