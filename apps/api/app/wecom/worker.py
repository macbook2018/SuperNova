"""Drain durable 微信客服 sync notifications and deliver one persisted reply per message."""

import hashlib
import json
import re
import time
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import structlog
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from app.api.channel_accounts import _usable
from app.api.wecom_kf import load_config
from app.channels.gateway import channel_event_key
from app.core.secret_encryption import decrypt_provider_api_key, encrypt_provider_api_key
from app.db.session import SessionLocal
from app.inbox import service as inbox
from app.models.catalog import Persona
from app.models.channel import ChannelAccount
from app.models.identity import ApiKey, Tenant, TenantMembership, User
from app.models.inbox import Conversation, ConversationMessage, InboxSettings
from app.models.wecom_kf import WeComBinding, WeComMessage, WeComWake
from app.schemas.gateway import ChatCompletionRequest
from app.wecom.protocol import ProviderError, WeComClient

logger = structlog.get_logger()
MAX_ATTEMPTS = 6


def _utc(value):
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _packed(customer, text):
    try:
        return encrypt_provider_api_key(json.dumps([customer, text]))
    except RuntimeError:
        raise ProviderError("wecom_credential_unavailable") from None


def _decrypt(value):
    try:
        return decrypt_provider_api_key(value)
    except RuntimeError:
        raise ProviderError("wecom_credential_unavailable") from None


def _credentials(binding):
    try:
        return load_config(binding)
    except RuntimeError:
        raise ProviderError("wecom_credential_unavailable") from None


def _account(db, channel_id, *, lock=False):
    query = (
        select(ChannelAccount)
        .where(
            ChannelAccount.id == channel_id,
            ChannelAccount.platform == "wecom_kf",
            ChannelAccount.mode == "official",
        )
        .execution_options(populate_existing=True)
    )
    return db.scalar(query.with_for_update() if lock else query)


def _record_error(account, code):
    account.last_error_code = code
    account.last_activity_at = account.last_error_at = datetime.now(UTC)


def _fail(db, job, account, code, retryable):
    _record_error(account, code)
    job.attempts += 1
    if retryable and job.attempts < MAX_ATTEMPTS:
        job.due_at = datetime.now(UTC) + timedelta(seconds=min(240, 2**job.attempts))
    elif isinstance(job, WeComWake):
        db.delete(job)
    else:
        job.state, job.payload = "failed", None
        account.failed_count += 1


def _reply_row(db, job):
    if job.inbox_inbound_id:
        return db.scalar(
            select(ConversationMessage).where(
                ConversationMessage.reply_to == job.inbox_inbound_id,
                ConversationMessage.role == "assistant",
                ConversationMessage.event_id == job.id.hex,
            )
        )


def _turn(db, account, job, customer, *, lock):
    source = inbox.Source.channel(account)
    if not job.inbox_inbound_id:
        # A pre-activation job may already exist when an operator takes over.
        query = select(Conversation).where(*source.scope(), Conversation.external_id == customer)
        conv = inbox.select_locked(db, query) if lock else db.scalar(query)
        return not conv or conv.state == "open", None, None
    try:
        conv, inbound = inbox.live_message(db, source, job.inbox_inbound_id, lock=lock)
    except HTTPException as exc:
        if exc.status_code == 404:
            return False, None, None
        raise
    policy = db.get(InboxSettings, source.tenant_id, populate_existing=True)
    allowed = policy.enabled and inbox.utc(inbound.created_at) >= inbox.utc(policy.enabled_at)
    return allowed and inbox.turn_open(conv, inbound), conv, inbound


def _operator_event(db, account, event):
    customer = event.get("external_userid")
    if (
        event.get("event_type") != "session_status_change"
        or event.get("open_kfid") != account.account_wxid
        or not isinstance(customer, str)
    ):
        return
    typ = event.get("change_type")
    if typ not in (1, 2, 3, 4):
        return
    conv = inbox.select_locked(
        db,
        select(Conversation).where(
            *inbox.Source.channel(account).scope(), Conversation.external_id == customer
        ),
    )
    if conv:
        if typ == 3:
            inbox.change_state(db, conv, "close", owner=True)
        elif conv.state != "closed":
            inbox.change_state(db, conv, "handoff")
        else:
            conv.state = "open"
            inbox.change_state(db, conv, "handoff")


def _async_failure(db, account, event):
    if event.get("open_kfid") != account.account_wxid or event.get("event_type") != "msg_send_fail":
        return
    msgid = event.get("fail_msgid")
    if not isinstance(msgid, str) or not re.fullmatch(r"[a-f0-9]{32}", msgid):
        return
    previous = db.scalar(
        select(WeComMessage)
        .where(
            WeComMessage.channel_id == account.id,
            WeComMessage.id == UUID(hex=msgid),
        )
        .with_for_update()
    )
    if previous and previous.state in {"send", "accepted"}:
        if previous.state == "accepted":
            account.sent_count -= 1
        failure = event.get("fail_type")
        code = f"wecom_delivery_{failure}" if type(failure) is int else "wecom_delivery_unknown"
        _fail(db, previous, account, code[:64], False)
        if reply := _reply_row(db, previous):
            reply.delivery = "failed"


def _stage_page(db, account, records, now):
    seen = set()
    for item in records:
        if not isinstance(item, dict):
            raise ProviderError("wecom_invalid_sync_page")
        if item.get("msgtype") == "event" and item.get("origin") == 4:
            # Failure notifications may arrive after a commit or after a network timeout.
            event = item.get("event")
            if isinstance(event, dict):
                _async_failure(db, account, event)
                _operator_event(db, account, event)
            continue
        if item.get("origin") not in (3, 5) or item.get("open_kfid") != account.account_wxid:
            continue
        msgid, customer = item.get("msgid"), item.get("external_userid")
        if not isinstance(msgid, str) or not (0 < len(msgid) <= 256):
            raise ProviderError("wecom_missing_msgid")
        stamp = item.get("send_time")
        if type(stamp) is not int or not 0 < stamp <= now.timestamp() + 300:
            raise ProviderError("wecom_invalid_message_time")
        sent = datetime.fromtimestamp(stamp, UTC)
        if not account.started_at or stamp < int(_utc(account.started_at).timestamp()):
            continue
        body = item.get("text")
        text = (
            body.get("content") if item.get("msgtype") == "text" and isinstance(body, dict) else ""
        )
        if item.get("origin") == 5:
            sender = item.get("servicer_userid")
            if (
                isinstance(sender, str)
                and 0 < len(sender) <= 512
                and isinstance(customer, str)
                and 0 < len(customer) <= 256
                and isinstance(text, str)
                and text.strip()
            ):
                human = inbox.receive(
                    db,
                    inbox.Source.channel(account),
                    customer,
                    "private",
                    ignore_erased=True,
                    role="human",
                    sender_id=sender,
                    text=text,
                    event_id=msgid,
                    delivery="accepted",
                    created_at=sent,
                )
                if human:
                    conv = db.get(Conversation, human.conversation_id)
                    if conv.state == "open" and human.epoch == conv.epoch:
                        inbox.change_state(db, conv, "handoff")
            continue
        if msgid in seen or db.scalar(
            select(WeComMessage.id).where(
                WeComMessage.channel_id == account.id,
                WeComMessage.msgid == msgid,
            )
        ):
            continue
        seen.add(msgid)
        job = WeComMessage(
            id=uuid4(),
            channel_id=account.id,
            msgid=msgid,
            state="generate",
            attempts=0,
            activation_at=account.started_at,
            sent_at_source=sent,
            due_at=now,
        )
        db.add(job)
        account.received_count += 1
        account.last_activity_at = now
        if not isinstance(customer, str) or not 0 < len(customer) <= 256:
            _fail(db, job, account, "wecom_invalid_customer", False)
        elif not isinstance(text, str) or not text.strip():
            _fail(db, job, account, "wecom_text_required", False)
        else:
            inbound = inbox.receive(
                db,
                inbox.Source.channel(account),
                customer,
                "private",
                ignore_erased=True,
                role="customer",
                sender_id=customer,
                text=text,
                event_id=msgid,
                created_at=sent,
            )
            if inbound:
                inbound.billing_event_key = channel_event_key(
                    account, "chat", "wecom-" + job.id.hex
                )
                job.inbox_inbound_id = inbound.id
            job.payload = _packed(customer, text)


def sync_one(db, client):
    now = datetime.now(UTC)
    wake = db.scalar(
        select(WeComWake)
        .where(WeComWake.due_at <= now)
        .order_by(WeComWake.due_at, WeComWake.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if not wake:
        return False
    binding = db.scalar(
        select(WeComBinding).where(WeComBinding.channel_id == wake.channel_id).with_for_update()
    )
    account = _account(db, wake.channel_id)
    if not account.enabled or not account.private_enabled:
        db.delete(wake)
        db.commit()
        return True
    error_code = None
    params = {"open_kfid": account.account_wxid, "limit": 100}
    if binding.cursor:
        params["cursor"] = binding.cursor
    try:
        if now - _utc(wake.notified_at) < timedelta(minutes=9):
            params["token"] = _decrypt(wake.token_ciphertext)
        page = client.call(_credentials(binding), "sync_msg", params)
        account = _account(db, wake.channel_id, lock=True)
        if not account.enabled or not account.private_enabled:
            db.delete(wake)
        else:
            if not binding.owner_scope:
                scope = hashlib.sha256(
                    f"{binding.corp_id}\0{account.account_wxid}".encode()
                ).hexdigest()
                try:
                    with db.begin_nested():
                        binding.owner_scope = scope
                        db.flush()
                except IntegrityError:
                    raise ProviderError("wecom_account_already_bound") from None
            cursor, more = page.get("next_cursor"), page.get("has_more")
            records = page.get("msg_list", [])
            if (
                not isinstance(records, list)
                or not isinstance(cursor, str)
                or not cursor
                or len(cursor) > 128
                or more not in (0, 1)
                or (more and cursor == binding.cursor)
            ):
                raise ProviderError("wecom_invalid_sync_page")
            # All accepted messages and the cursor are committed together or replayed together.
            try:
                with db.begin_nested():
                    _stage_page(db, account, records, now)
            except HTTPException as exc:
                raise ProviderError("wecom_inbox_event_conflict") from exc
            binding.cursor = cursor
            if more:
                wake.attempts = 0
            else:
                db.delete(wake)
    except ProviderError as exc:
        error_code = exc.code
        account = _account(db, wake.channel_id, lock=True)
        if exc.code == "wecom_95007" and "token" in params:
            wake.notified_at = now - timedelta(minutes=10)
            _fail(db, wake, account, exc.code, True)
        else:
            _fail(db, wake, account, exc.code, exc.retryable)
    event_id = hashlib.sha256(wake.id.bytes).hexdigest()[:16]
    db.commit()
    if error_code:
        logger.warning("wecom_sync_failed", event_id=event_id, error_code=error_code)
    return True


def _active_identity(db, current):
    key = db.get(ApiKey, current.api_key_id)
    tenant = db.get(Tenant, current.tenant_id)
    user = db.get(User, key.user_id)
    active_member = db.scalar(
        select(TenantMembership.id).where(
            TenantMembership.tenant_id == current.tenant_id,
            TenantMembership.user_id == user.id,
            TenantMembership.status == "active",
        )
    )
    if (
        key.tenant_id != tenant.id
        or not _usable(key)
        or user.status != "active"
        or tenant.status != "active"
        or not active_member
    ):
        raise ProviderError("wecom_inactive_membership_or_key")
    return key, tenant, user


def generate_reply(account, customer, text, job_id, session_factory):
    from app.api.gateway import GatewayPrincipal, run_channel_chat

    with session_factory() as db:
        current = _account(db, account.id)
        key, tenant, user = _active_identity(db, current)
        persona = db.get(Persona, current.persona_id)
        if persona is None or persona.tenant_id != tenant.id or not persona.enabled:
            raise ProviderError("wecom_persona_unavailable")
        principal = GatewayPrincipal(
            api_key=key, tenant=tenant, user=user, identity_id=key.id, channel=current
        )
        try:
            payload = ChatCompletionRequest(
                model=persona.slug, user=customer, messages=[{"role": "user", "content": text}]
            )
        except ValidationError:
            # A provider record outside the gateway limits must not block the delivery queue.
            raise ProviderError("wecom_invalid_inbound_message") from None
        result = run_channel_chat(
            db,
            principal,
            payload,
            request_id=str(job_id),
            idempotency_key="wecom-" + job_id.hex,
            channel=current,
            inbox_inbound_id=db.get(WeComMessage, job_id).inbox_inbound_id,
        )
        status = result.status_code
        result = json.loads(result.body)
        if status >= 400:
            raise ProviderError(
                str((result.get("error") or {}).get("code", "wecom_gateway_error"))[:64]
            )
        choices = result.get("choices") or []
        first = choices[0] if isinstance(choices, list) and choices else None
        message = first.get("message") if isinstance(first, dict) else None
        reply = message.get("content") if isinstance(message, dict) else None
        if not isinstance(reply, str) or not reply.strip():
            raise ProviderError("wecom_empty_model_reply")
        # One outbound text per inbound message; cutting encoded bytes preserves the WeCom limit.
        return reply.encode("utf-8")[:2048].decode("utf-8", errors="ignore")


def deliver_one(db, client, session_factory=SessionLocal, generate=generate_reply):
    now = datetime.now(UTC)
    job = db.scalar(
        select(WeComMessage)
        .where(WeComMessage.state.in_(("generate", "send")), WeComMessage.due_at <= now)
        .order_by(WeComMessage.due_at, WeComMessage.id)
        .limit(1)
        .with_for_update(skip_locked=True)
    )
    if not job:
        return False
    # Sending holds the account lock through the bounded remote call; once stop returns,
    # no earlier reply can start sending. Never hold this lock across a gateway call.
    account = _account(db, job.channel_id, lock=job.state == "send")
    error_code = None
    sent = _utc(job.sent_at_source)
    try:
        if (
            not account.enabled
            or not account.private_enabled
            or not account.started_at
            or _utc(job.activation_at) != _utc(account.started_at)
        ):
            job.state, job.payload = "stopped", None
        elif now - sent >= timedelta(hours=48):
            raise ProviderError("wecom_reply_window_expired")
        else:
            customer, text = json.loads(_decrypt(job.payload))
            allowed, conv, _ = _turn(db, account, job, customer, lock=job.state == "send")
            if not allowed:
                job.state, job.payload = "stopped", None
                if queued := _reply_row(db, job):
                    queued.delivery = "suppressed"
            elif job.state == "generate":
                reply = generate(account, customer, text, job.id, session_factory)
                allowed, conv, inbound = _turn(db, account, job, customer, lock=True)
                if conv and inbound and allowed:
                    inbox.add_reply(
                        db,
                        conv,
                        inbound,
                        text=reply,
                        sender_id="AI",
                        event_id=job.id.hex,
                        delivery="pending",
                    )
                if allowed:
                    job.payload, job.state, job.attempts = _packed(customer, reply), "send", 0
                else:
                    job.state, job.payload = "stopped", None
            else:
                _active_identity(db, account)
                config = _credentials(db.get(WeComBinding, account.id))
                # The agent may have taken over in the official client since our last sync.
                state = client.call(
                    config,
                    "service_state/get",
                    {
                        "open_kfid": account.account_wxid,
                        "external_userid": customer,
                    },
                ).get("service_state")
                if type(state) is not int or state not in (0, 1, 2, 3, 4):
                    raise ProviderError("wecom_unknown_service_state", True)
                if state in (2, 3, 4):
                    if conv:
                        inbox.change_state(
                            db, conv, "close" if state == 4 else "handoff", owner=True
                        )
                    job.state, job.payload = "stopped", None
                else:
                    payload = {
                        "touser": customer,
                        "open_kfid": account.account_wxid,
                        "msgid": job.id.hex,
                        "msgtype": "text",
                        "text": {"content": text},
                    }
                    try:
                        client.call(config, "send_msg", payload)
                    except ProviderError as exc:
                        # Duplicate ID is an acknowledgement of an earlier ambiguous attempt.
                        if exc.code != "wecom_95033":
                            raise
                    job.state, job.payload = "accepted", None
                    if queued := _reply_row(db, job):
                        queued.delivery = "accepted"
                    account.sent_count += 1
                    account.last_activity_at = account.last_success_at = now
    except (ProviderError, HTTPException) as exc:
        account = _account(db, job.channel_id, lock=True)
        if isinstance(exc, ProviderError):
            error_code = exc.code
            _fail(db, job, account, error_code, exc.retryable)
        else:
            detail = exc.detail if isinstance(exc.detail, dict) else {}
            error_code = str(detail.get("code", "wecom_gateway_error"))[:64]
            _fail(
                db,
                job,
                account,
                error_code,
                exc.status_code in {429, 502, 503, 504} or error_code == "idempotency_in_progress",
            )
    if job.state in {"failed", "stopped"} and (queued := _reply_row(db, job)):
        queued.delivery = "failed" if job.state == "failed" else "suppressed"
    event_id = hashlib.sha256(job.id.bytes).hexdigest()[:16]
    state = job.state
    db.commit()
    if error_code:
        logger.warning(
            "wecom_delivery_failed", event_id=event_id, state=state, error_code=error_code
        )
    elif state == "accepted":
        logger.info("wecom_delivery_accepted", event_id=event_id)
    return True


def main():
    client = WeComClient()
    while True:
        try:
            with SessionLocal() as db:
                synced = sync_one(db, client)
            with SessionLocal() as db:
                delivered = deliver_one(db, client)
            if not synced and not delivered:
                time.sleep(2)
        except SQLAlchemyError:
            logger.warning("wecom_worker_database_retry")
            time.sleep(3)


if __name__ == "__main__":
    main()
