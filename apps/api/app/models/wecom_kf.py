from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import DateTime, ForeignKey, Index, Integer, String, Text, UniqueConstraint, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class WeComBinding(Base):
    __tablename__ = "wecom_kf_bindings"

    channel_id: Mapped[UUID] = mapped_column(
        ForeignKey("channel_accounts.id", ondelete="CASCADE"), primary_key=True
    )
    corp_id: Mapped[str] = mapped_column(String(128))
    app_scope: Mapped[str] = mapped_column(String(64))
    credentials: Mapped[str] = mapped_column(Text)
    # Claimed only after the provider accepts a sync for this app and open_kfid.
    owner_scope: Mapped[str | None] = mapped_column(String(64), unique=True)
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    cursor: Mapped[str | None] = mapped_column(String(128))


class WeComWake(Base):
    __tablename__ = "wecom_kf_wakes"
    __table_args__ = (
        UniqueConstraint("channel_id", "token_hash", name="uq_wecom_wake_token"),
        Index("ix_wecom_wake_due", "due_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    channel_id: Mapped[UUID] = mapped_column(
        ForeignKey("wecom_kf_bindings.channel_id", ondelete="CASCADE")
    )
    token_hash: Mapped[str] = mapped_column(String(64))
    token_ciphertext: Mapped[str] = mapped_column(Text)
    notified_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)


class WeComMessage(Base):
    __tablename__ = "wecom_kf_messages"
    __table_args__ = (
        UniqueConstraint("channel_id", "msgid", name="uq_wecom_account_message"),
        Index("ix_wecom_message_due", "state", "due_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    channel_id: Mapped[UUID] = mapped_column(
        ForeignKey("wecom_kf_bindings.channel_id", ondelete="CASCADE")
    )
    msgid: Mapped[str] = mapped_column(String(256))
    # Keep the original ID after erasure so a queued job cannot recreate a deleted turn.
    inbox_inbound_id: Mapped[UUID | None] = mapped_column(Uuid)
    # Payload contains external_userid and either input or generated text. Erase on completion.
    payload: Mapped[str | None] = mapped_column(Text)
    state: Mapped[str] = mapped_column(String(20))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    activation_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    sent_at_source: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
