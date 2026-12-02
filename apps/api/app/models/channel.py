from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ChannelAccount(Base):
    __tablename__ = "channel_accounts"
    __table_args__ = (
        UniqueConstraint("tenant_id", "id", name="uq_channel_tenant_id"),
        UniqueConstraint("tenant_id", "platform", "account_wxid", name="uq_channel_binding"),
        UniqueConstraint("source_account_id", name="uq_channel_source_account"),
        UniqueConstraint("api_key_id", name="uq_channel_api_key"),
        ForeignKeyConstraint(
            ["tenant_id", "persona_id"],
            ["personas.tenant_id", "personas.id"],
            name="fk_channel_persona",
            ondelete="RESTRICT",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "api_key_id"],
            ["api_keys.tenant_id", "api_keys.id"],
            name="fk_channel_api_key",
            ondelete="RESTRICT",
        ),
        CheckConstraint(
            "(platform = 'wechat' AND mode IN ('wextool', 'astrbot')) OR "
            "(platform = 'wecom_kf' AND mode = 'official')",
            name="ck_channel_platform_mode",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id", ondelete="CASCADE"))
    source_account_id: Mapped[UUID] = mapped_column(Uuid, default=uuid4)
    platform: Mapped[str] = mapped_column(String(16))
    account_wxid: Mapped[str] = mapped_column(String(255))
    mode: Mapped[str] = mapped_column(String(16))
    name: Mapped[str] = mapped_column(String(80))
    persona_id: Mapped[UUID] = mapped_column(Uuid)
    api_key_id: Mapped[UUID] = mapped_column(Uuid)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    private_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    prevent_self_reply: Mapped[bool] = mapped_column(Boolean, default=True)
    group_rules: Mapped[dict] = mapped_column(JSON, default=dict)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_activity_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_code: Mapped[str | None] = mapped_column(String(64))
    received_count: Mapped[int] = mapped_column(BigInteger, default=0)
    sent_count: Mapped[int] = mapped_column(BigInteger, default=0)
    failed_count: Mapped[int] = mapped_column(BigInteger, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
