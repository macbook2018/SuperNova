"""Isolated payment provider adapter. Only the test harness can issue simulator outcomes."""

from __future__ import annotations

import hashlib
import hmac
from collections.abc import Iterable
from datetime import UTC, datetime
from typing import Literal, Protocol, get_args
from uuid import UUID

from fastapi import HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.payments import PaymentOrder, PaymentRefund, SimulatorRecord

EventKind = Literal["payment.succeeded", "payment.failed", "refund.succeeded", "refund.failed"]


class ProviderEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", from_attributes=True)

    event_id: str = Field(min_length=1, max_length=128)
    kind: EventKind
    merchant_id: str = Field(min_length=1, max_length=100)
    order_id: UUID
    refund_id: UUID | None = None
    amount_minor: int = Field(strict=True, gt=0, le=2**63 - 1)
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    provider_reference: str = Field(min_length=1, max_length=128)
    occurred_at: AwareDatetime


class PaymentProvider(Protocol):
    name: str
    merchant_id: str

    def stage_instruction(
        self,
        db: Session,
        order: PaymentOrder,
        refund: PaymentRefund | None = None,
    ) -> None:
        """Durably stage the idempotent request in the same transaction as the order."""
        ...

    def verify(self, body: bytes, signature: str) -> ProviderEvent: ...

    def query(self, db: Session, order: PaymentOrder) -> Iterable[ProviderEvent]: ...


def wallet_mode() -> str:
    settings = get_settings()
    if (settings.alipay_page_enabled or settings.wechat_native_enabled
            or settings.environment.lower() in {"prod", "production"}):
        return "live"
    return "sandbox"


def simulator_enabled() -> bool:
    settings = get_settings()
    return bool(
        not settings.alipay_page_enabled
        and not settings.wechat_native_enabled
        and settings.payment_simulator_enabled
        and settings.environment.lower() in {"development", "test", "local"}
        and len(settings.payment_simulator_secret) >= 32
        and 1 <= len(settings.payment_simulator_merchant.strip()) <= 100
    )


def _statement_event(record: SimulatorRecord) -> ProviderEvent:
    occurred_at = record.occurred_at
    if occurred_at.tzinfo is None:  # SQLite drops the timezone on round trip.
        occurred_at = occurred_at.replace(tzinfo=UTC)
    return ProviderEvent(
        event_id=record.event_id,
        kind=record.kind,
        merchant_id=record.merchant_id,
        order_id=record.order_id,
        refund_id=record.refund_id,
        amount_minor=record.amount_minor,
        currency=record.currency,
        provider_reference=record.provider_reference,
        occurred_at=occurred_at.astimezone(UTC),
    )


class SimulatorProvider:
    name = "simulator"

    def __init__(self, merchant_id: str, secret: bytes) -> None:
        self.merchant_id = merchant_id
        self._secret = secret

    def stage_instruction(
        self,
        db: Session,
        order: PaymentOrder,
        refund: PaymentRefund | None = None,
    ) -> None:
        # The simulator accepts the instruction locally. A network adapter must stage
        # an outbox entry here and dispatch it after commit, with the same stable ID.
        object_id = refund.id if refund else order.id
        operation = "refund" if refund else "payment"
        db.add(
            SimulatorRecord(
                event_id=f"sim:{operation}.requested:{object_id}",
                kind=f"{operation}.requested",
                merchant_id=self.merchant_id,
                order_id=order.id,
                refund_id=refund.id if refund else None,
                provider_reference=f"sim-{'refund' if refund else 'pay'}-{object_id.hex}",
                amount_minor=refund.amount_minor if refund else order.amount_minor,
                currency=order.currency,
                occurred_at=datetime.now(UTC),
            )
        )
        db.flush()

    def sign(self, body: bytes) -> str:
        return hmac.new(self._secret, body, hashlib.sha256).hexdigest()

    def verify(self, body: bytes, signature: str) -> ProviderEvent:
        if (
            not signature
            or not signature.isascii()
            or len(signature) != 64
            or not hmac.compare_digest(self.sign(body), signature)
        ):
            raise HTTPException(status_code=401, detail="payment_signature_invalid")
        try:
            event = ProviderEvent.model_validate_json(body)
            return event.model_copy(update={"occurred_at": event.occurred_at.astimezone(UTC)})
        except ValidationError:
            raise HTTPException(status_code=422, detail="invalid_payment_event") from None

    def query(self, db: Session, order: PaymentOrder) -> Iterable[ProviderEvent]:
        records = db.scalars(
            select(SimulatorRecord)
            .where(
                SimulatorRecord.order_id == order.id,
                SimulatorRecord.merchant_id == self.merchant_id,
                SimulatorRecord.kind.in_(get_args(EventKind)),
            )
            .order_by(SimulatorRecord.occurred_at, SimulatorRecord.event_id)
        )
        # Model an official status lookup per transfer, which reports one outcome.
        # Confirmed transfers dominate earlier/delayed failures. Release failed
        # refund holds before recovering any subsequent successful refund.
        outcomes: dict[UUID | None, ProviderEvent] = {}
        for record in records:
            previous = outcomes.get(record.refund_id)
            if previous is None or not previous.kind.endswith(".succeeded"):
                outcomes[record.refund_id] = _statement_event(record)
        priority = {
            "payment.succeeded": 0,
            "payment.failed": 0,
            "refund.failed": 1,
            "refund.succeeded": 2,
        }
        return sorted(
            outcomes.values(), key=lambda event: (priority[event.kind], event.occurred_at)
        )


def _simulator() -> SimulatorProvider:
    if not simulator_enabled():
        raise HTTPException(status_code=503, detail="payment_simulator_disabled")
    settings = get_settings()
    return SimulatorProvider(
        settings.payment_simulator_merchant.strip(), settings.payment_simulator_secret.encode()
    )


def get_payment_provider(channel: str | None = None) -> PaymentProvider:
    settings = get_settings()
    if channel == "alipay_page" or (
        channel is None and settings.alipay_page_enabled and not settings.wechat_native_enabled
    ):
        from app.billing.alipay_checkout import get_alipay_provider

        return get_alipay_provider()
    if channel == "wechat_native" or (channel is None and settings.wechat_native_enabled):
        from app.billing.wechat_native import get_native_provider

        return get_native_provider()
    return _simulator()


def simulate_event(
    db: Session,
    order: PaymentOrder,
    *,
    kind: EventKind,
    refund: PaymentRefund | None = None,
    occurred_at: datetime | None = None,
) -> tuple[bytes, str]:
    """Represent the external merchant; commit separately before delivery or query."""
    provider = _simulator()
    is_refund = kind.startswith("refund.")
    if is_refund != bool(refund) or (refund and refund.order_id != order.id):
        raise ValueError("refund must match the simulator order")
    object_id = refund.id if refund else order.id
    event_id = f"sim:{kind}:{object_id}"
    record = db.get(SimulatorRecord, event_id)
    if record is None:
        operation = "refund" if is_refund else "payment"
        instruction = db.get(SimulatorRecord, f"sim:{operation}.requested:{object_id}")
        if instruction is None or instruction.merchant_id != provider.merchant_id:
            raise ValueError("no matching instruction for this simulator merchant")
        record = SimulatorRecord(
            event_id=event_id,
            kind=kind,
            merchant_id=provider.merchant_id,
            order_id=instruction.order_id,
            refund_id=instruction.refund_id,
            provider_reference=instruction.provider_reference,
            amount_minor=instruction.amount_minor,
            currency=instruction.currency,
            occurred_at=occurred_at or datetime.now(UTC),
        )
        db.add(record)
        db.flush()
    body = _statement_event(record).model_dump_json().encode()
    return body, provider.sign(body)
