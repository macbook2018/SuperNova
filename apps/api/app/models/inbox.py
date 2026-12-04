from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class InboxSettings(Base):
    __tablename__ = "inbox_settings"
    __table_args__ = (CheckConstraint("retention_days BETWEEN 1 AND 365"),)

    tenant_id: Mapped[UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    enabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retention_days: Mapped[int] = mapped_column(Integer, default=30)


class InboxSource(Base):
    """Server-only credential for a web site or an official channel adapter."""

    __tablename__ = "inbox_sources"

    tenant_id: Mapped[UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    platform: Mapped[str] = mapped_column(String(16), primary_key=True)
    source_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    name: Mapped[str] = mapped_column(String(80))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)


class ErasedInboxEvent(Base):
    """A content-free receipt prevents a durable adapter replay from restoring erased text."""

    __tablename__ = "inbox_erased_events"

    tenant_id: Mapped[UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), primary_key=True
    )
    event_hash: Mapped[str] = mapped_column(String(64), primary_key=True)


class Conversation(Base):
    __tablename__ = "inbox_conversations"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "platform", "source_id", "external_id", name="uq_inbox_scope"
        ),
        UniqueConstraint("tenant_id", "id", name="uq_inbox_tenant_id"),
        ForeignKeyConstraint(
            ["tenant_id", "assignee_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.user_id"],
        ),
        CheckConstraint("kind IN ('private','group')"),
        CheckConstraint("state IN ('open','waiting','human','closed')"),
        Index("ix_inbox_updated", "tenant_id", "updated_at", "id"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    platform: Mapped[str] = mapped_column(String(16))
    source_id: Mapped[UUID] = mapped_column(Uuid)
    source_name: Mapped[str] = mapped_column(String(80))
    external_id: Mapped[str] = mapped_column(String(512))
    kind: Mapped[str] = mapped_column(String(8))
    state: Mapped[str] = mapped_column(String(12), default="open")
    assignee_id: Mapped[UUID | None] = mapped_column(Uuid)
    epoch: Mapped[int] = mapped_column(Integer, default=0)
    last_seq: Mapped[int] = mapped_column(Integer, default=0)
    read_seq: Mapped[int] = mapped_column(Integer, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ConversationMessage(Base):
    __tablename__ = "inbox_messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "conversation_id"],
            ["inbox_conversations.tenant_id", "inbox_conversations.id"],
            ondelete="CASCADE",
        ),
        UniqueConstraint("conversation_id", "seq", name="uq_inbox_seq"),
        UniqueConstraint("conversation_id", "role", "event_id", name="uq_inbox_event"),
        CheckConstraint("role IN ('customer','assistant','human')"),
        CheckConstraint(
            "delivery IN ('received','pending','released','gateway_returned',"
            "'accepted','failed','suppressed')"
        ),
        Index("ix_inbox_expiry", "tenant_id", "created_at"),
        Index("ix_inbox_reply_to", "reply_to"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(Uuid)
    conversation_id: Mapped[UUID] = mapped_column(Uuid)
    seq: Mapped[int] = mapped_column(Integer)
    epoch: Mapped[int] = mapped_column(Integer)
    role: Mapped[str] = mapped_column(String(12))
    sender_id: Mapped[str] = mapped_column(String(512))
    sender_name: Mapped[str] = mapped_column(String(256), default="")
    text: Mapped[str] = mapped_column(Text)
    event_id: Mapped[str | None] = mapped_column(String(256))
    billing_event_key: Mapped[str | None] = mapped_column(String(160))
    reply_to: Mapped[UUID | None] = mapped_column(Uuid)
    delivery: Mapped[str] = mapped_column(String(24))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
