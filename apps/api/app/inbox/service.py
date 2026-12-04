"""Transactional conversation primitives. Callers own commit and external delivery."""

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import delete, exists, insert, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.billing import BillingReservation
from app.models.inbox import Conversation, ConversationMessage, ErasedInboxEvent, InboxSettings


def error(status, code, message):
    return HTTPException(status, detail={"code": code, "message": message})


def utc(value):
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def cutoff(policy):
    return datetime.now(UTC) - timedelta(days=policy.retention_days if policy else 30)


@dataclass(frozen=True)
class Source:
    tenant_id: UUID
    platform: str
    source_id: UUID
    name: str

    @classmethod
    def channel(cls, account):
        return cls(account.tenant_id, account.platform, account.source_account_id, account.name)

    def scope(self):
        return (
            Conversation.tenant_id == self.tenant_id,
            Conversation.platform == self.platform,
            Conversation.source_id == self.source_id,
        )


def select_locked(db, query):
    return db.scalar(query.with_for_update().execution_options(populate_existing=True))


def find_conversation(db, tenant_id, cid, *, source=None, lock=False):
    query = select(Conversation).where(Conversation.tenant_id == tenant_id, Conversation.id == cid)
    if source:
        query = query.where(*source.scope())
    row = select_locked(db, query) if lock else db.scalar(query)
    if row is None:
        raise error(404, "conversation_not_found", "会话不存在")
    return row


def recording_policy(db, tenant_id):
    return db.scalar(
        select(InboxSettings)
        .where(InboxSettings.tenant_id == tenant_id)
        .with_for_update(read=True)
        .execution_options(populate_existing=True)
    )


def open_conversation(db, source, external_id, kind):
    query = select(Conversation).where(*source.scope(), Conversation.external_id == external_id)
    row = select_locked(db, query)
    if row is None:
        try:
            with db.begin_nested():
                row = Conversation(
                    tenant_id=source.tenant_id,
                    platform=source.platform,
                    source_id=source.source_id,
                    source_name=source.name,
                    external_id=external_id,
                    kind=kind,
                    updated_at=datetime.now(UTC),
                )
                db.add(row)
                db.flush()
        except IntegrityError:
            row = select_locked(db, query)
            if row is None:
                raise
    if row.kind != kind:
        raise error(409, "conversation_kind_conflict", "会话类型与已保存记录不一致")
    return row


def append_message(
    db,
    conv,
    *,
    role,
    text,
    sender_id,
    sender_name="",
    event_id=None,
    delivery="received",
    reply_to=None,
    created_at=None,
):
    if event_id is not None:
        existing = db.scalar(
            select(ConversationMessage).where(
                ConversationMessage.conversation_id == conv.id,
                ConversationMessage.role == role,
                ConversationMessage.event_id == event_id,
            )
        )
        if existing is not None:
            if (existing.text, existing.sender_id, existing.reply_to) != (
                text,
                sender_id,
                reply_to,
            ):
                raise error(409, "inbox_event_conflict", "该消息标识已用于其他内容")
            return existing
    if conv.state == "closed" and role == "customer":
        conv.state, conv.assignee_id = "open", None
        conv.epoch += 1
    conv.last_seq += 1
    conv.updated_at = datetime.now(UTC)
    message = ConversationMessage(
        tenant_id=conv.tenant_id,
        conversation_id=conv.id,
        seq=conv.last_seq,
        epoch=conv.epoch,
        role=role,
        text=text,
        sender_id=sender_id,
        sender_name=sender_name,
        event_id=event_id,
        reply_to=reply_to,
        delivery=delivery,
        created_at=created_at or conv.updated_at,
    )
    db.add(message)
    db.flush()
    return message


def event_digest(source, external_id, role, event_id):
    encoded = json.dumps(
        [
            str(source.tenant_id),
            source.platform,
            str(source.source_id),
            external_id,
            role,
            event_id,
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(encoded.encode()).hexdigest()


def receive(db: Session, source, external_id, kind, *, ignore_erased=False, **values):
    policy = recording_policy(db, source.tenant_id)
    at = values.get("created_at")
    if (
        not policy
        or not policy.enabled
        or (at and (utc(at) < max(utc(policy.enabled_at), cutoff(policy))))
    ):
        return None
    conv = open_conversation(db, source, external_id, kind)
    # Check after locking the conversation, including when deletion raced its creation.
    if source.platform != "wechat" and values.get("event_id"):
        digest = event_digest(source, external_id, values["role"], values["event_id"])
        if db.get(ErasedInboxEvent, (source.tenant_id, digest)):
            if not ignore_erased:
                raise error(410, "inbox_content_erased", "原消息已删除或过期")
            if not conv.last_seq:
                db.delete(conv)
                db.flush()
            return None
    result = append_message(db, conv, **values)
    if utc(result.created_at) < cutoff(policy):
        if ignore_erased:
            return None
        raise error(410, "inbox_content_erased", "原消息已过期")
    return result


def live_message(db, source, message_id, *, lock=True):
    query = (
        select(Conversation)
        .join(ConversationMessage, ConversationMessage.conversation_id == Conversation.id)
        .where(
            *source.scope(),
            ConversationMessage.id == message_id,
            ConversationMessage.tenant_id == source.tenant_id,
        )
    )
    # Lock only the conversation, in the same order as claim, delete and delivery.
    if lock:
        query = query.with_for_update(of=Conversation).execution_options(populate_existing=True)
    conv = db.scalar(query)
    if conv:
        message = db.get(ConversationMessage, message_id, populate_existing=True)
        policy = db.get(InboxSettings, source.tenant_id, populate_existing=True)
        if message and utc(message.created_at) >= cutoff(policy):
            return conv, message
    raise error(404, "message_not_found", "消息已删除、过期或不存在")


def turn_open(conv, inbound):
    return inbound.role == "customer" and conv.state == "open" and conv.epoch == inbound.epoch


def add_reply(db, conv, inbound, *, text, sender_id, event_id, delivery, sender_name=""):
    if inbound.role != "customer" or inbound.conversation_id != conv.id:
        raise error(409, "invalid_reply_target", "回复必须关联本会话的客户消息")
    return append_message(
        db,
        conv,
        role="assistant",
        text=text,
        sender_id=sender_id,
        sender_name=sender_name,
        event_id=event_id,
        reply_to=inbound.id,
        delivery=delivery if turn_open(conv, inbound) else "suppressed",
    )


def change_state(db, conv, action, user_id=None, owner=False):
    if action == "read":
        conv.read_seq = conv.last_seq
        return
    if action == "handoff":
        if conv.state in {"waiting", "human"}:
            return
        if conv.state == "closed":
            raise error(409, "conversation_closed", "会话已结束")
        conv.state = "waiting"
    elif action == "claim":
        if conv.state == "human" and conv.assignee_id == user_id:
            return
        if conv.state not in {"open", "waiting"}:
            raise error(409, "claim_conflict", "会话已被接手或已结束")
        conv.state, conv.assignee_id = "human", user_id
        conv.read_seq = conv.last_seq
    elif action == "close":
        if conv.assignee_id and conv.assignee_id != user_id and not owner:
            raise error(403, "assignee_required", "需要负责人或所有者权限")
        if conv.state == "closed":
            return
        conv.state = "closed"
    else:
        raise error(404, "action_not_found", "未知接待操作")
    conv.epoch += 1
    conv.updated_at = datetime.now(UTC)
    db.execute(
        update(ConversationMessage)
        .where(
            ConversationMessage.conversation_id == conv.id,
            ConversationMessage.role == "assistant",
            ConversationMessage.delivery == "pending",
        )
        .values(delivery="suppressed")
    )
    db.flush()


def erase_replays(db, conv, boundary=None):
    events = select(ConversationMessage.billing_event_key).where(
        ConversationMessage.conversation_id == conv.id,
        ConversationMessage.billing_event_key.is_not(None),
    )
    if boundary:
        events = events.where(ConversationMessage.created_at < boundary)
    if conv.platform != "wechat":
        source = Source(conv.tenant_id, conv.platform, conv.source_id, conv.source_name)
        ids = select(ConversationMessage.role, ConversationMessage.event_id).where(
            ConversationMessage.conversation_id == conv.id,
            ConversationMessage.role.in_(("customer", "human")),
            ConversationMessage.event_id.is_not(None),
        )
        if boundary:
            ids = ids.where(ConversationMessage.created_at < boundary)
        for batch in db.execute(ids).partitions(500):
            db.execute(
                insert(ErasedInboxEvent),
                [
                    {
                        "tenant_id": conv.tenant_id,
                        "event_hash": event_digest(source, conv.external_id, role, eid),
                    }
                    for role, eid in batch
                ],
            )
    db.execute(
        update(BillingReservation)
        .where(
            BillingReservation.tenant_id == conv.tenant_id, BillingReservation.event_key.in_(events)
        )
        .values(response_json=None)
        .execution_options(synchronize_session=False)
    )


def purge_expired(db, policy):
    boundary = cutoff(policy)
    # Lock conversations first, matching append/delete/claim lock order.
    stale = exists(
        select(ConversationMessage.id).where(
            ConversationMessage.conversation_id == Conversation.id,
            ConversationMessage.created_at < boundary,
        )
    )
    rows = db.scalars(
        select(Conversation)
        .where(Conversation.tenant_id == policy.tenant_id, stale)
        .order_by(Conversation.id)
        .with_for_update()
    ).all()
    for conv in rows:
        erase_replays(db, conv, boundary)
        db.execute(
            delete(ConversationMessage).where(
                ConversationMessage.conversation_id == conv.id,
                ConversationMessage.created_at < boundary,
            )
        )
        if not db.scalar(select(exists().where(ConversationMessage.conversation_id == conv.id))):
            db.delete(conv)
    db.flush()
