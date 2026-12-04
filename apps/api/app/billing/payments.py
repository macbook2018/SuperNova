"""Order and refund state transitions. The caller commits once after successful completion."""

import hashlib
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.billing import commercial
from app.billing.money import currency_minor_unit_exponent
from app.billing.payment_journal import (
    pending_topup_refunds_minor,
    post_transaction,
    wallet_balance_minor,
)
from app.billing.payment_provider import ProviderEvent, _simulator, get_payment_provider
from app.models.billing import BillingAuditEvent, BillingPlan, TenantBillingPolicy
from app.models.identity import Tenant
from app.models.payments import PaymentEvent, PaymentOrder, PaymentRefund

PAYMENT_EVENT_MAX_BYTES = 16_384


def _lock_tenant(db: Session, tenant_id: UUID) -> None:
    if db.scalar(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update()) is None:
        raise HTTPException(status_code=404, detail="tenant_not_found")


def _locked_order(db: Session, tenant_id: UUID, order_id: UUID) -> PaymentOrder:
    _lock_tenant(db, tenant_id)
    order = db.scalar(
        select(PaymentOrder)
        .where(
            PaymentOrder.id == order_id,
            PaymentOrder.tenant_id == tenant_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if order is None:
        raise HTTPException(status_code=404, detail="payment_order_not_found")
    return order


def order_for_checkout(db: Session, tenant_id: UUID, order_id: UUID) -> PaymentOrder:
    order = _locked_order(db, tenant_id, order_id)
    if (
        order.state == "pending"
        and order.kind != "topup"
        and commercial.subscription_term_conflicts(db, order, datetime.now(UTC))
    ):
        raise HTTPException(409, detail="此订单对应的套餐周期已变更，请刷新账单查看当前订阅。")
    return order


def _validate_key(key: str) -> None:
    if not 1 <= len(key) <= 128 or any(not 33 <= ord(char) <= 126 for char in key):
        raise HTTPException(status_code=422, detail="invalid_idempotency_key")


def _validate_amount(amount: int | None) -> None:
    if type(amount) is not int or not 1 <= amount <= 2**63 - 1:
        raise HTTPException(status_code=422, detail="invalid_payment_amount")


def create_order(
    db: Session,
    tenant_id: UUID,
    *,
    kind: str,
    idempotency_key: str,
    channel: str | None = None,
    plan_id: UUID | None = None,
    amount_minor: int | None = None,
    actor_user_id: UUID | None = None,
) -> PaymentOrder:
    provider = get_payment_provider(channel)
    _validate_key(idempotency_key)
    if kind == "topup":
        _validate_amount(amount_minor)
        if plan_id is not None:
            raise HTTPException(status_code=422, detail="topup_has_no_plan")
    elif kind not in {"purchase", "renew", "upgrade", "downgrade"} or (
        amount_minor is not None or plan_id is None
    ):
        raise HTTPException(status_code=422, detail="invalid_subscription_order")
    _lock_tenant(db, tenant_id)
    existing = db.scalar(
        select(PaymentOrder).where(
            PaymentOrder.tenant_id == tenant_id, PaymentOrder.idempotency_key == idempotency_key
        )
    )
    if existing:
        if (
            (channel is not None and existing.provider != channel)
            or existing.kind != kind
            or existing.plan_id != plan_id
            or (kind == "topup" and existing.amount_minor != amount_minor)
        ):
            raise HTTPException(status_code=409, detail="idempotency_key_conflict")
        return existing
    if kind == "topup":
        policy = db.get(TenantBillingPolicy, tenant_id)
        currency = policy.currency if policy else "CNY"
        exponent = currency_minor_unit_exponent(currency)
        if currency == "CNY" and amount_minor < 1000:
            raise HTTPException(
                422, detail={"code": "topup_minimum", "message": "单次充值最低 10 元"}
            )
        snapshot = {"revision": 1, "kind": "topup"}
    else:
        amount_minor, currency, snapshot = commercial.quote_subscription(
            db, tenant_id, kind, plan_id
        )
        _validate_amount(amount_minor)
        exponent = db.get(BillingPlan, plan_id).currency_exponent
    order = PaymentOrder(
        tenant_id=tenant_id,
        kind=kind,
        idempotency_key=idempotency_key,
        plan_id=plan_id,
        amount_minor=amount_minor,
        currency=currency,
        currency_exponent=exponent,
        pricing_snapshot=dict(
            snapshot, amount_minor=amount_minor, currency=currency, currency_exponent=exponent
        ),
        provider=provider.name,
        merchant_id=provider.merchant_id,
    )
    db.add(order)
    db.flush()
    if provider.name in {"wechat_native", "alipay_page"} and currency != "CNY":
        raise HTTPException(422, detail="当前支付渠道仅支持人民币")
    provider.stage_instruction(db, order)
    db.add(
        BillingAuditEvent(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action="payment_order_created",
            subject_type="payment_order",
            subject_id=str(order.id),
            metadata_json={
                "order_id": str(order.id),
                "amount_minor": order.amount_minor,
                "currency": order.currency,
            },
        )
    )
    return order


def _require_refundable_funds(db: Session, order: PaymentOrder, amount_minor: int) -> None:
    if order.state not in {"paid", "partially_refunded"}:
        raise HTTPException(409, detail={
            "code": "order_not_refundable", "message": "此订单当前不可退款",
        })
    pending = db.scalar(
        select(func.coalesce(func.sum(PaymentRefund.amount_minor), 0)).where(
            PaymentRefund.order_id == order.id,
            PaymentRefund.state.in_(("requested", "pending")),
        )
    )
    if amount_minor > order.amount_minor - order.refunded_minor - int(pending or 0):
        raise HTTPException(409, detail={
            "code": "refund_exceeds_payment", "message": "申请超过订单剩余可退金额",
        })
    if order.kind == "topup":
        mode = "sandbox" if order.provider == "simulator" else "live"
        available = (
            wallet_balance_minor(db, order.tenant_id, order.currency, mode)
            - pending_topup_refunds_minor(db, order.tenant_id, order.currency, mode)
            - commercial.held_wallet_minor(db, order.tenant_id, order.currency, mode)
        )
        if amount_minor > available:
            raise HTTPException(409, detail={
                "code": "insufficient_wallet_balance", "message": "剩余可用余额不足以退还该金额",
            })


def request_refund(
    db: Session,
    tenant_id: UUID,
    order_id: UUID,
    *,
    amount_minor: int,
    idempotency_key: str,
    actor_user_id: UUID | None = None,
    reason: str = "",
    origin: str = "customer",
) -> PaymentRefund:
    _validate_key(idempotency_key)
    _validate_amount(amount_minor)
    order = _locked_order(db, tenant_id, order_id)
    existing = db.scalar(
        select(PaymentRefund).where(
            PaymentRefund.order_id == order.id,
            PaymentRefund.idempotency_key == idempotency_key,
        )
    )
    if existing:
        if (existing.amount_minor, existing.reason or "", existing.origin) != (
            amount_minor, reason, origin
        ):
            raise HTTPException(status_code=409, detail="idempotency_key_conflict")
        return existing
    _require_refundable_funds(db, order, amount_minor)
    refund = PaymentRefund(
        order_id=order.id, amount_minor=amount_minor, idempotency_key=idempotency_key,
        state="requested", origin=origin, reason=reason or None,
    )
    db.add(refund)
    db.flush()
    db.add(
        BillingAuditEvent(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action="payment_refund_requested",
            subject_type="payment_refund",
            subject_id=str(refund.id),
            metadata_json={
                "order_id": str(order.id),
                "amount_minor": refund.amount_minor,
                "currency": order.currency,
            },
        )
    )
    return refund


def _apply_payment(db: Session, order: PaymentOrder, event: ProviderEvent) -> None:
    if order.provider_reference not in (None, event.provider_reference):
        raise HTTPException(status_code=409, detail="payment_reference_mismatch")
    order.provider_reference = event.provider_reference
    if order.payment_tx_id is not None:
        # A direct query can omit send_pay_date. A delayed signed notification
        # supplies the payment day without creating another receipt or term.
        if (order.pricing_snapshot.get("alipay_query_time_estimated")
                and event.event_id.startswith("alipay:") and event.kind == "payment.succeeded"):
            order.paid_at = event.occurred_at
            snapshot = dict(order.pricing_snapshot)
            snapshot.pop("alipay_query_time_estimated")
            order.pricing_snapshot = snapshot
        return
    if event.kind == "payment.failed":
        order.state = "failed"
        return
    mode = "live" if order.provider in {"wechat_native", "alipay_page"} else "sandbox"
    journal = post_transaction(
        db,
        tenant_id=order.tenant_id,
        currency=order.currency,
        kind="payment",
        reference_id=str(order.id),
        idempotency_key=f"{mode}:pay:{order.id}",
        mode=mode,
        positive_account="wallet" if order.kind == "topup" else "subscription",
        negative_account="clearing",
        amount_minor=order.amount_minor,
        metadata={"order_id": str(order.id), "provider_reference": event.provider_reference,
                  "provider": order.provider, "merchant_id": order.merchant_id},
    )
    order.payment_tx_id = journal.id
    order.paid_at = event.occurred_at
    order.state = "paid"
    if order.kind != "topup":
        commercial.apply_subscription_payment(db, order)


def _apply_refund(
    db: Session,
    order: PaymentOrder,
    refund: PaymentRefund,
    event: ProviderEvent,
) -> None:
    if refund.state in {"requested", "rejected"}:
        raise HTTPException(409, detail="退款申请尚未获得批准")
    if refund.provider_reference not in (None, event.provider_reference):
        raise HTTPException(status_code=409, detail="refund_reference_mismatch")
    refund.provider_reference = event.provider_reference
    if refund.refund_tx_id is not None:
        return
    if event.kind == "refund.failed":
        refund.state = "failed"
        refund.next_check_at = None
        refund.channel_message = "支付渠道已确认退款关闭"
        return
    if refund.state == "failed":
        # An earlier failure released this hold. Late success can settle only if
        # the same funds remain free; otherwise the statement flags it for review.
        _require_refundable_funds(db, order, refund.amount_minor)
    if not order.payment_tx_id or order.refunded_minor + refund.amount_minor > order.amount_minor:
        raise HTTPException(status_code=409, detail="refund_exceeds_payment")
    mode = "sandbox" if order.provider == "simulator" else "live"
    journal = post_transaction(
        db,
        tenant_id=order.tenant_id,
        currency=order.currency,
        kind="refund",
        reference_id=str(refund.id),
        idempotency_key=f"{mode}:refund:{refund.id}",
        mode=mode,
        positive_account="clearing",
        negative_account="wallet" if order.kind == "topup" else "subscription",
        amount_minor=refund.amount_minor,
        metadata={
            "order_id": str(order.id),
            "refund_id": str(refund.id),
            "original_transaction_id": str(order.payment_tx_id),
            "provider": order.provider, "merchant_id": order.merchant_id,
            "provider_reference": event.provider_reference,
        },
    )
    order.refunded_minor += refund.amount_minor
    order.state = "refunded" if order.refunded_minor == order.amount_minor else "partially_refunded"
    refund.refund_tx_id = journal.id
    refund.refunded_at = event.occurred_at
    refund.state = "refunded"
    refund.channel_message = None
    refund.next_check_at = None
    if order.kind != "topup":
        commercial.apply_subscription_refund(db, order, refund)


def _apply_event(db: Session, order: PaymentOrder, event: ProviderEvent, provider) -> bool:
    if (
        order.provider != provider.name
        or event.merchant_id != provider.merchant_id
        or event.merchant_id != order.merchant_id
        or order.id != event.order_id
        or order.currency != event.currency
    ):
        raise HTTPException(status_code=409, detail="payment_identity_mismatch")
    if event.kind.startswith("refund.") != (event.refund_id is not None):
        raise HTTPException(status_code=422, detail="invalid_refund_reference")
    refund = None
    expected_amount = order.amount_minor
    if event.refund_id:
        refund = db.scalar(
            select(PaymentRefund)
            .where(PaymentRefund.order_id == order.id, PaymentRefund.id == event.refund_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if refund is None:
            raise HTTPException(status_code=409, detail="refund_instruction_missing")
        expected_amount = refund.amount_minor
    if expected_amount != event.amount_minor:
        raise HTTPException(status_code=409, detail="payment_amount_mismatch")
    digest = hashlib.sha256(event.model_dump_json().encode()).hexdigest()
    previous = db.get(PaymentEvent, event.event_id)
    if previous:
        same_alipay_receipt = (
            provider.name == "alipay_page" and previous.kind == event.kind == "payment.succeeded"
            and previous.order_id == order.id and order.payment_tx_id is not None
            and previous.provider_reference == order.provider_reference == event.provider_reference
        )
        # Alipay can send a new notification time for the same signed trade.
        # Merchant, order, currency and amount were all verified above.
        if previous.payload_hash != digest and not same_alipay_receipt:
            raise HTTPException(status_code=409, detail="conflicting_payment_event")
        return False
    try:
        if refund is None:
            _apply_payment(db, order, event)
        else:
            _apply_refund(db, order, refund, event)
        db.add(
            PaymentEvent(
                event_id=event.event_id,
                order_id=order.id,
                refund_id=event.refund_id,
                kind=event.kind,
                payload_hash=digest,
                provider_reference=event.provider_reference,
                occurred_at=event.occurred_at,
            )
        )
        db.flush()
    except IntegrityError as exc:
        # Different tenants do not share a lock. The provider's globally unique
        # event and transfer IDs arbitrate conflicting simultaneous deliveries.
        pg_state = getattr(exc.orig, "sqlstate", None)
        sqlite_code = getattr(exc.orig, "sqlite_errorname", None)
        if pg_state != "23505" and sqlite_code not in {
            "SQLITE_CONSTRAINT_UNIQUE",
            "SQLITE_CONSTRAINT_PRIMARYKEY",
        }:
            raise
        db.rollback()
        raise HTTPException(status_code=409, detail="conflicting_payment_reference") from exc
    return True


def accept_callback(db: Session, raw_body: bytes, signature: str) -> PaymentOrder:
    provider = _simulator()
    if len(raw_body) > PAYMENT_EVENT_MAX_BYTES:
        raise HTTPException(status_code=413, detail="payment_event_too_large")
    event = provider.verify(raw_body, signature)
    tenant_id = db.scalar(select(PaymentOrder.tenant_id).where(PaymentOrder.id == event.order_id))
    if tenant_id is None:
        raise HTTPException(status_code=404, detail="payment_order_not_found")
    order = _locked_order(db, tenant_id, event.order_id)
    _apply_event(db, order, event, provider)
    return order


def query_order(
    db: Session, tenant_id: UUID, order_id: UUID, *, actor_user_id: UUID | None = None
) -> PaymentOrder:
    order = _locked_order(db, tenant_id, order_id)
    provider = get_payment_provider(order.provider)
    if provider.merchant_id != order.merchant_id or provider.name != order.provider:
        raise HTTPException(status_code=409, detail="payment_merchant_mismatch")
    applied = []
    for event in provider.query(db, order):
        if _apply_event(db, order, event, provider):
            applied.append(event.event_id)
    if applied:
        db.add(
            BillingAuditEvent(
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                action="payment_provider_query_applied",
                subject_type="payment_order",
                subject_id=str(order.id),
                metadata_json={"provider": provider.name, "verified_event_ids": applied},
            )
        )
    return order
