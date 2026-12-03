"""Payment instructions, verified evidence and the independent simulator statement."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PaymentOrder(Base):
    __tablename__ = "billing_payment_orders"
    __table_args__ = (
        UniqueConstraint("tenant_id", "idempotency_key", name="uq_payment_order_key"),
        UniqueConstraint(
            "provider",
            "merchant_id",
            "provider_reference",
            name="uq_payment_order_provider_reference",
        ),
        CheckConstraint(
            "amount_minor > 0 AND refunded_minor BETWEEN 0 AND amount_minor",
            name="ck_payment_order_amount",
        ),
        CheckConstraint(
            "kind IN ('topup','purchase','renew','upgrade','downgrade')",
            name="ck_payment_order_kind",
        ),
        CheckConstraint(
            "state IN ('pending','failed','paid','partially_refunded','refunded')",
            name="ck_payment_order_state",
        ),
        Index("ix_payment_orders_merchant_day", "provider", "merchant_id", "paid_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(ForeignKey("tenants.id", ondelete="RESTRICT"))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    kind: Mapped[str] = mapped_column(String(16))
    plan_id: Mapped[UUID | None] = mapped_column(ForeignKey("billing_plans.id"))
    subscription_id: Mapped[UUID | None] = mapped_column(ForeignKey("tenant_subscriptions.id"))
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    refunded_minor: Mapped[int] = mapped_column(BigInteger, default=0)
    currency: Mapped[str] = mapped_column(String(3))
    currency_exponent: Mapped[int] = mapped_column(Integer)
    pricing_snapshot: Mapped[dict] = mapped_column(JSON)
    provider: Mapped[str] = mapped_column(String(24))
    merchant_id: Mapped[str] = mapped_column(String(100))
    provider_reference: Mapped[str | None] = mapped_column(String(128))
    payment_tx_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("billing_ledger_transactions.id"), unique=True
    )
    state: Mapped[str] = mapped_column(String(20), default="pending")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    paid_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PaymentRefund(Base):
    __tablename__ = "billing_payment_refunds"
    __table_args__ = (
        UniqueConstraint("order_id", "idempotency_key", name="uq_payment_refund_key"),
        Index("ix_payment_refunds_day", "refunded_at"),
        CheckConstraint("amount_minor > 0", name="ck_payment_refund_amount"),
        CheckConstraint("state IN ('requested','rejected','pending','failed','refunded')",
                        name="ck_payment_refund_state"),
        Index("ix_payment_refunds_next_check", "state", "next_check_at"),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("billing_payment_orders.id"))
    idempotency_key: Mapped[str] = mapped_column(String(128))
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(16), default="pending")
    origin: Mapped[str] = mapped_column(String(12), default="customer", server_default="customer")
    reason: Mapped[str | None] = mapped_column(String(300))
    review_note: Mapped[str | None] = mapped_column(String(300))
    reviewed_by_user_id: Mapped[UUID | None] = mapped_column(ForeignKey("users.id"))
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    channel_message: Mapped[str | None] = mapped_column(String(300))
    accepted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    next_check_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    provider_reference: Mapped[str | None] = mapped_column(String(128), unique=True)
    refund_tx_id: Mapped[UUID | None] = mapped_column(
        ForeignKey("billing_ledger_transactions.id"), unique=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    refunded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PaymentEvent(Base):
    __tablename__ = "billing_payment_events"
    __table_args__ = (Index("ix_payment_events_order", "order_id"),)

    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    order_id: Mapped[UUID] = mapped_column(ForeignKey("billing_payment_orders.id"))
    refund_id: Mapped[UUID | None] = mapped_column(ForeignKey("billing_payment_refunds.id"))
    kind: Mapped[str] = mapped_column(String(24))
    payload_hash: Mapped[str] = mapped_column(String(64))
    provider_reference: Mapped[str] = mapped_column(String(128))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    received_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SimulatorRecord(Base):
    """Provider-side fixture data, written only by the isolated test merchant."""

    __tablename__ = "billing_simulator_statement"
    __table_args__ = (
        Index("ix_sim_statement_order_time", "order_id", "occurred_at"),
        Index("ix_sim_statement_merchant_day", "merchant_id", "occurred_at"),
    )

    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    kind: Mapped[str] = mapped_column(String(24))
    merchant_id: Mapped[str] = mapped_column(String(100))
    provider_reference: Mapped[str] = mapped_column(String(128))
    order_id: Mapped[UUID] = mapped_column(Uuid)
    refund_id: Mapped[UUID | None] = mapped_column(Uuid)
    amount_minor: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str] = mapped_column(String(3))
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
