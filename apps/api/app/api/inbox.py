import secrets
from dataclasses import replace
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import exists, func, or_, select

from app.api.deps import CurrentPrincipal, DatabaseSession
from app.core.security import hash_secret
from app.inbox.service import (
    Source,
    add_reply,
    change_state,
    cutoff,
    erase_replays,
    error,
    find_conversation,
    live_message,
    purge_expired,
    receive,
    recording_policy,
    select_locked,
    turn_open,
    utc,
)
from app.models.identity import Tenant, User
from app.models.inbox import Conversation, ConversationMessage, InboxSettings, InboxSource

router = APIRouter(prefix="/inbox", tags=["对话记录"])
Page = Annotated[int, Query(ge=1)]
Size = Annotated[int, Query(ge=1, le=100)]
InboxPlatform = Literal["wechat", "web"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SettingsInput(Input):
    enabled: bool
    retention_days: int = Field(ge=1, le=365)


class SourceInput(Input):
    platform: Literal["web"]
    source_id: UUID
    name: str = Field(min_length=1, max_length=80)


class MessageInput(Input):
    external_id: str = Field(min_length=1, max_length=512)
    kind: Literal["private", "group"]
    role: Literal["customer", "assistant", "human"]
    sender_id: str = Field(min_length=1, max_length=512)
    sender_name: str = Field(default="", max_length=256)
    text: str = Field(min_length=1, max_length=200000)
    event_id: str = Field(min_length=1, max_length=256)
    reply_to: UUID | None = None


class DeliveryInput(Input):
    delivery: Literal["accepted", "failed"]


class BulkDeleteInput(Input):
    platform: InboxPlatform
    conversation_ids: list[UUID] = Field(min_length=1, max_length=100)


def owner(principal):
    if principal.membership.role != "owner":
        raise error(403, "inbox_owner_required", "需要工作空间所有者权限")


def settings_view(policy):
    return {
        "enabled": bool(policy and policy.enabled),
        "retention_days": policy.retention_days if policy else 30,
    }


@router.get("/settings")
def get_settings(principal: CurrentPrincipal, db: DatabaseSession):
    return settings_view(db.get(InboxSettings, principal.tenant.id))


@router.put("/settings")
def put_settings(body: SettingsInput, principal: CurrentPrincipal, db: DatabaseSession):
    owner(principal)
    tid = principal.tenant.id
    # Serialize first-time creation without taking a tenant billing lock on normal ingress.
    if not db.get(InboxSettings, tid):
        db.scalar(select(Tenant.id).where(Tenant.id == tid).with_for_update())
    policy = select_locked(db, select(InboxSettings).where(InboxSettings.tenant_id == tid))
    if policy is None:
        policy = InboxSettings(tenant_id=tid, enabled=False, retention_days=30)
        db.add(policy)
    if body.enabled and not policy.enabled:
        policy.enabled_at = datetime.now(UTC)
    policy.enabled = body.enabled
    # An extension must never make already expired records visible again.
    policy.retention_days = min(policy.retention_days, body.retention_days)
    purge_expired(db, policy)
    policy.retention_days = body.retention_days
    db.commit()
    return settings_view(policy)


@router.post("/sources")
def issue_source(body: SourceInput, principal: CurrentPrincipal, db: DatabaseSession):
    owner(principal)
    tid = principal.tenant.id
    db.scalar(select(Tenant.id).where(Tenant.id == tid).with_for_update())
    row = db.get(InboxSource, (tid, body.platform, body.source_id))
    if row is None:
        row = InboxSource(tenant_id=tid, platform=body.platform, source_id=body.source_id)
        db.add(row)
    secret = "sn_inbox_" + secrets.token_urlsafe(32)
    row.name, row.token_hash = body.name, hash_secret(secret)
    db.commit()
    return {"platform": row.platform, "source_id": row.source_id, "secret": secret}


def get_source(db: DatabaseSession, authorization: Annotated[str | None, Header()] = None):
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() == "bearer" and token.startswith("sn_inbox_"):
        row = db.scalar(
            select(InboxSource)
            .join(Tenant)
            .where(
                InboxSource.token_hash == hash_secret(token),
                InboxSource.platform == "web",
                Tenant.status == "active",
            )
        )
        if row:
            return Source(row.tenant_id, row.platform, row.source_id, row.name)
    raise error(401, "invalid_inbox_token", "来源凭据无效")


Adapter = Annotated[Source, Depends(get_source)]


def message_view(row):
    return {
        key: getattr(row, key)
        for key in (
            "id",
            "conversation_id",
            "role",
            "sender_id",
            "sender_name",
            "text",
            "delivery",
            "created_at",
            "seq",
            "reply_to",
        )
    }


def receipt(row):
    return {"id": row.id, "conversation_id": row.conversation_id, "delivery": row.delivery}


@router.post("/channel/messages")
def write_message(body: MessageInput, source: Adapter, db: DatabaseSession):
    if not body.text.strip():
        raise error(422, "empty_message", "消息内容不能为空")
    if body.role == "assistant":
        if not body.reply_to:
            raise error(422, "reply_target_required", "请提供本轮客户消息 ID")
        policy = recording_policy(db, source.tenant_id)
        conv, inbound = live_message(db, source, body.reply_to)
        if conv.external_id != body.external_id or conv.kind != body.kind:
            raise error(404, "message_not_found", "客户消息不属于当前会话")
        if not policy or not policy.enabled or utc(inbound.created_at) < utc(policy.enabled_at):
            raise error(409, "recording_disabled", "此轮对话已停止记录")
        row = add_reply(
            db,
            conv,
            inbound,
            text=body.text,
            sender_id=body.sender_id,
            sender_name=body.sender_name,
            event_id=body.event_id,
            delivery="pending",
        )
    else:
        if body.reply_to is not None:
            raise error(422, "unexpected_reply_target", "仅 AI 回复使用 reply_to")
        row = receive(
            db,
            source,
            body.external_id,
            body.kind,
            role=body.role,
            text=body.text,
            sender_id=body.sender_id,
            sender_name=body.sender_name,
            event_id=body.event_id,
            delivery="accepted" if body.role == "human" else "received",
        )
        if row is None:
            raise error(409, "recording_disabled", "该工作空间尚未启用对话记录")
        if body.role == "human":
            conv = db.get(Conversation, row.conversation_id)
            if conv.state == "open" and row.epoch == conv.epoch:
                change_state(db, conv, "handoff")
    db.commit()
    return receipt(row)


class GenerateInput(Input):
    model: str = Field(min_length=1, max_length=80)


@router.post("/channel/messages/{mid}/generate")
def generate(
    mid: UUID,
    body: GenerateInput,
    source: Adapter,
    db: DatabaseSession,
    gateway_key: Annotated[str, Header(alias="X-SuperNova-API-Key")],
):
    from app.api.gateway import _gateway_chat, get_gateway_principal
    from app.billing.entitlements import require_current_subscription
    from app.schemas.gateway import ChatCompletionRequest

    actor = get_gateway_principal(db, "Bearer " + gateway_key)
    if source.platform != "web" or actor.channel or actor.tenant.id != source.tenant_id:
        raise error(403, "inbox_gateway_scope", "需要同一站点租户的通用网关密钥")
    require_current_subscription(db, source.tenant_id)
    policy = recording_policy(db, source.tenant_id)
    conv, inbound = live_message(db, source, mid)
    if not policy or not policy.enabled or utc(inbound.created_at) < utc(policy.enabled_at):
        raise error(409, "recording_disabled", "此轮对话已停止记录")
    if inbound.role != "customer":
        raise error(422, "invalid_reply_target", "请选择客户消息")
    if not turn_open(conv, inbound):
        raise error(409, "human_service", "会话已进入人工接待")
    event_id = "web-" + mid.hex
    inbound.billing_event_key = event_id
    payload = ChatCompletionRequest(
        model=body.model,
        user=conv.external_id,
        messages=[{"role": "user", "content": inbound.text}],
    )
    actor = replace(
        actor, inbox_source=source, inbox_inbound_id=mid, channel_session_id=conv.id.hex
    )
    db.commit()
    _gateway_chat(db, actor, payload, str(mid), event_id)
    row = db.scalar(
        select(ConversationMessage).where(
            ConversationMessage.tenant_id == source.tenant_id,
            ConversationMessage.reply_to == mid,
            ConversationMessage.event_id == event_id,
            ConversationMessage.role == "assistant",
        )
    )
    if row is None:
        raise error(410, "inbox_content_erased", "原回复已删除或过期")
    return receipt(row)


@router.post("/channel/messages/{mid}/release")
def release(mid: UUID, source: Adapter, db: DatabaseSession):
    policy = recording_policy(db, source.tenant_id)
    conv, row = live_message(db, source, mid)
    if (
        not policy
        or not policy.enabled
        or row.role != "assistant"
        or conv.state != "open"
        or row.epoch != conv.epoch
        or row.delivery not in {"pending", "released"}
        or utc(row.created_at) < utc(policy.enabled_at)
    ):
        raise error(409, "reply_suppressed", "当前状态无法发送该回复")
    row.delivery = "released"
    db.commit()
    return {**receipt(row), "text": row.text}


@router.patch("/channel/messages/{mid}/delivery")
def delivery(mid: UUID, body: DeliveryInput, source: Adapter, db: DatabaseSession):
    _, row = live_message(db, source, mid)
    if row.role != "assistant" or row.delivery not in {"released", "accepted", body.delivery}:
        raise error(409, "invalid_delivery_transition", "投递状态不允许此变更")
    row.delivery = body.delivery
    db.commit()
    return receipt(row)


@router.post("/channel/conversations/{cid}/handoff")
def handoff(cid: UUID, source: Adapter, db: DatabaseSession):
    conv = find_conversation(db, source.tenant_id, cid, source=source, lock=True)
    change_state(db, conv, "handoff")
    db.commit()
    return {"state": conv.state}


def page_data(db, query, order, page, size):
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    return db.execute(query.order_by(*order).offset((page - 1) * size).limit(size)).all(), total


@router.get("/conversations")
def conversations(
    principal: CurrentPrincipal,
    db: DatabaseSession,
    page: Page = 1,
    page_size: Size = 20,
    keyword: Annotated[str, Query(max_length=200)] = "",
    platform: InboxPlatform | None = None,
    source_id: UUID | None = None,
    conversation_id: UUID | None = None,
    kind: Literal["private", "group"] | None = None,
    state: Literal["open", "waiting", "human", "closed"] | None = None,
    unread: bool = False,
    updated_from: datetime | None = None,
    updated_to: datetime | None = None,
):
    tid = principal.tenant.id
    conv, msg = Conversation, ConversationMessage
    match = (
        msg.tenant_id == tid,
        msg.conversation_id == conv.id,
        msg.created_at >= cutoff(db.get(InboxSettings, tid)),
    )
    messages = select(msg.id).where(*match).correlate(conv)
    unread_count = (
        select(func.count(msg.id))
        .where(*match, msg.role == "customer", msg.seq > conv.read_seq)
        .correlate(conv)
        .scalar_subquery()
    )
    preview = (
        select(msg.text)
        .where(*match)
        .order_by(msg.seq.desc())
        .limit(1)
        .correlate(conv)
        .scalar_subquery()
    )
    customer_name = (
        select(msg.sender_name)
        .where(*match, msg.role == "customer", msg.sender_name != "")
        .order_by(msg.seq.desc())
        .limit(1)
        .correlate(conv)
        .scalar_subquery()
    )
    query = (
        select(conv, unread_count, func.substr(preview, 1, 110), User.display_name, customer_name)
        .outerjoin(User, User.id == conv.assignee_id)
        .where(conv.tenant_id == tid, exists(messages))
    )
    if keyword.strip():
        needle = keyword.strip()
        fields = (msg.text, msg.sender_name, msg.sender_id)
        query = query.where(
            or_(
                conv.external_id.icontains(needle, autoescape=True),
                exists(
                    messages.where(or_(*[f.icontains(needle, autoescape=True) for f in fields]))
                ),
            )
        )
    if conversation_id:
        query = query.where(conv.id == conversation_id)
    if platform:
        query = query.where(conv.platform == platform)
    if source_id:
        query = query.where(conv.source_id == source_id)
    if kind:
        query = query.where(conv.kind == kind)
    if state:
        query = query.where(conv.state == state)
    if unread:
        query = query.where(unread_count > 0)
    if updated_from:
        query = query.where(conv.updated_at >= utc(updated_from))
    if updated_to:
        query = query.where(conv.updated_at <= utc(updated_to))
    rows, total = page_data(db, query, (conv.updated_at.desc(), conv.id.desc()), page, page_size)
    return {
        "total": total,
        "items": [
            {
                **{
                    k: getattr(row, k)
                    for k in (
                        "id",
                        "platform",
                        "source_id",
                        "source_name",
                        "external_id",
                        "kind",
                        "state",
                        "assignee_id",
                        "updated_at",
                    )
                },
                "unread": count,
                "preview": preview_text,
                "assignee_name": name,
                "title": nickname if nickname and row.kind == "private" else row.external_id,
            }
            for row, count, preview_text, name, nickname in rows
        ],
    }


@router.get("/sources")
def list_sources(
    principal: CurrentPrincipal, db: DatabaseSession, platform: InboxPlatform | None = None
):
    query = select(Conversation.source_id, Conversation.source_name).where(
        Conversation.tenant_id == principal.tenant.id
    )
    if platform:
        query = query.where(Conversation.platform == platform)
    rows = db.execute(query.distinct().order_by(Conversation.source_name)).all()
    return [{"id": sid, "name": name} for sid, name in dict(rows).items()]


@router.get("/channel/conversations/{cid}/messages")
def channel_history(
    cid: UUID,
    source: Adapter,
    db: DatabaseSession,
    external_id: Annotated[str, Query(min_length=1, max_length=512)],
    page: Page = 1,
    page_size: Size = 50,
):
    conv = find_conversation(db, source.tenant_id, cid, source=source)
    if conv.external_id != external_id:
        raise error(404, "conversation_not_found", "会话不存在")
    msg = ConversationMessage
    query = select(msg).where(
        msg.tenant_id == source.tenant_id,
        msg.conversation_id == cid,
        msg.created_at >= cutoff(db.get(InboxSettings, source.tenant_id)),
        msg.delivery.in_(("received", "released", "accepted")),
    )
    rows, total = page_data(db, query, (msg.created_at.desc(), msg.seq.desc()), page, page_size)
    return {"total": total, "items": [message_view(row[0]) for row in reversed(rows)]}


@router.get("/conversations/{cid}/messages")
def history(
    cid: UUID,
    principal: CurrentPrincipal,
    db: DatabaseSession,
    page: Page = 1,
    page_size: Size = 50,
):
    tid = principal.tenant.id
    find_conversation(db, tid, cid)
    msg = ConversationMessage
    query = select(msg).where(
        msg.tenant_id == tid,
        msg.conversation_id == cid,
        msg.created_at >= cutoff(db.get(InboxSettings, tid)),
    )
    rows, total = page_data(db, query, (msg.created_at.desc(), msg.seq.desc()), page, page_size)
    return {"total": total, "items": [message_view(row[0]) for row in reversed(rows)]}


@router.post("/conversations/{cid}/{action}")
def action(
    cid: UUID,
    action: Literal["read", "handoff", "claim", "close"],
    principal: CurrentPrincipal,
    db: DatabaseSession,
    through_seq: Annotated[int | None, Query(ge=0)] = None,
):
    conv = find_conversation(db, principal.tenant.id, cid, lock=True)
    if action == "read" and through_seq is not None:
        conv.read_seq = max(conv.read_seq, min(through_seq, conv.last_seq))
    else:
        change_state(db, conv, action, principal.user.id, principal.membership.role == "owner")
    db.commit()
    return {"state": conv.state, "assignee_id": conv.assignee_id}


def erase_conversation(db, conv):
    erase_replays(db, conv)
    db.delete(conv)


@router.post("/conversations/bulk-delete")
def bulk_erase(body: BulkDeleteInput, principal: CurrentPrincipal, db: DatabaseSession):
    owner(principal)
    ids = set(body.conversation_ids)
    conversations = db.scalars(
        select(Conversation)
        .where(
            Conversation.tenant_id == principal.tenant.id,
            Conversation.platform == body.platform,
            Conversation.id.in_(ids),
        )
        .order_by(Conversation.id)
        .with_for_update()
    ).all()
    if len(conversations) != len(ids):
        raise error(404, "conversation_not_found", "部分会话已不存在或不属于当前渠道")
    for conv in conversations:
        erase_conversation(db, conv)
    db.commit()
    return {"deleted_count": len(conversations)}


@router.delete("/conversations/{cid}", status_code=204)
def erase(cid: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    owner(principal)
    conv = find_conversation(db, principal.tenant.id, cid, lock=True)
    erase_conversation(db, conv)
    db.commit()
    return Response(status_code=204)
