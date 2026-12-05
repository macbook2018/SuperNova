"""Price and reserve only a tenant's explicitly authorized sandbox resource excess."""

from datetime import UTC, datetime
from decimal import ROUND_CEILING, Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing.commercial import (
    _aware,
    _error,
    ai_points,
    held_wallet_minor,
    overage_collection_available,
    prepaid_resource_allowed,
)
from app.billing.payment_journal import (
    pending_topup_refunds_minor,
    post_transaction,
    wallet_balance_minor,
)
from app.billing.payment_provider import wallet_mode
from app.billing.pricing import quote_resource_overage, round_invoice_minor
from app.core.config import get_settings
from app.models.billing import BillingAuditEvent, BillingPlan, BillingReservation


def reserve_resource(*, policy, subscription, entitlement, price, used, held, units):
    code = entitlement.resource_code
    total = used + held + units
    hard = entitlement.hard_limit_units
    if not prepaid_resource_allowed(policy, subscription, entitlement) or (
        hard is not None and total > hard
    ):
        raise _error(429, "quota_exceeded", f"套餐资源额度不足：{code}")
    # Unsettled estimates cannot consume the tenant's included units and thereby
    # trigger a charge for another request. Wait until the allocation is known.
    if held and used < entitlement.included_units:
        raise _error(409, "included_quota_pending", f"套餐内额度正在结算，请稍后重试：{code}")
    if code in {"platform_input_tokens", "platform_output_tokens"}:
        if not price or price.currency != policy.currency:
            raise _error(409, "overage_price_missing", "平台模型缺少同币种的价格版本")
        per_million = (
            price.input_per_million_minor
            if code == "platform_input_tokens"
            else price.output_per_million_minor
        )
        rate = per_million / Decimal(1_000_000)
    else:
        rate = entitlement.overage_rate_minor_per_unit
    quote = quote_resource_overage(
        previous_units=used,
        requested_units=units,
        included_units=entitlement.included_units,
        overage_rate_minor_per_unit=rate,
    )
    return {
        "included": units - quote.overage_units,
        "reserved": units,
        "rate": str(rate),
    }


def reserve_money(db, reservation, subscription, policy, snapshot):
    if not snapshot:
        return
    # A token tariff includes the platform request. An authorized model-request
    # tariff similarly includes the generic API request when both are exceeded.
    if reservation.model_source == "platform":
        has_token_tariff = any(
            Decimal(row["rate"]) > 0
            for code, row in snapshot.items()
            if code.endswith("_tokens")
        )
        if has_token_tariff and "platform_model_requests" in snapshot:
            snapshot["platform_model_requests"]["rate"] = "0"
        if "api_requests" in snapshot and (
            has_token_tariff or "platform_model_requests" in snapshot
        ):
            snapshot["api_requests"]["rate"] = "0"
    cap = policy.overage_budget_minor
    amount = sum(
        (row["reserved"] - row["included"]) * Decimal(row["rate"]) for row in snapshot.values()
    )
    hold = int(amount.to_integral_value(rounding=ROUND_CEILING))
    spent, term_holds = db.execute(
        select(
            func.coalesce(func.sum(BillingReservation.overage_charged_minor), 0),
            func.coalesce(func.sum(BillingReservation.overage_hold_minor), 0),
        ).where(
            BillingReservation.tenant_id == subscription.tenant_id,
            BillingReservation.subscription_id == subscription.id,
            BillingReservation.overage_currency == policy.currency,
            BillingReservation.period_start == reservation.period_start,
            BillingReservation.overage_wallet_mode == wallet_mode(),
        )
    ).one()
    if spent + term_holds + hold > cap:
        raise _error(429, "overage_cap_exceeded", "已达到本订阅周期授权的超额消费上限")
    tenant_id, currency = subscription.tenant_id, policy.currency
    available = (
        wallet_balance_minor(db, tenant_id, currency, wallet_mode())
        - held_wallet_minor(db, tenant_id, currency)
        - pending_topup_refunds_minor(db, tenant_id, currency)
    )
    if hold > available:
        raise _error(402, "wallet_balance_insufficient", "钱包可用余额不足")
    reservation.overage_wallet_mode = wallet_mode()
    reservation.overage_authorized_at = datetime.now(UTC)
    reservation.overage_snapshot = snapshot
    reservation.overage_currency = currency
    reservation.overage_hold_minor = hold


def settle_money(db: Session, reservation, usage_record, trusted_usage, *, was_released: bool):
    snapshot = reservation.overage_snapshot
    if not snapshot or was_released:
        return
    if reservation.state == "unknown":
        return
    res_id = str(reservation.id)
    if (
        not overage_collection_available()
        or reservation.overage_authorized_at is None
        or reservation.overage_wallet_mode != wallet_mode()
        or (wallet_mode() == "sandbox" and _aware(reservation.overage_authorized_at)
            < get_settings().billing_sandbox_overage_effective_at)
    ):
        db.add(
            BillingAuditEvent(
                tenant_id=reservation.tenant_id,
                action="paused_overage_waived",
                subject_type="billing_reservation",
                subject_id=res_id,
                reason="测试计费已暂停，本次预留仅核对、不追扣",
                metadata_json={},
            )
        )
        reservation.overage_hold_minor = 0
        return
    quantities = {
        "api_requests": 1,
        "platform_model_requests": 1,
        "platform_input_tokens": (trusted_usage or {}).get("prompt_tokens", 0),
        "platform_output_tokens": (trusted_usage or {}).get("completion_tokens", 0),
    }
    quantities["ai_points"] = ai_points(
        quantities["platform_input_tokens"], quantities["platform_output_tokens"]
    )
    charges = []
    details = {}
    for code, row in snapshot.items():
        actual = quantities[code] if usage_record.status == "succeeded" else 0
        # Never collect a surprise provider overrun. Phase 5C flags it for review.
        billable = max(0, min(actual, row["reserved"]) - row["included"])
        exact = Decimal(row["rate"]) * billable
        charges.append(exact)
        details[code] = {"units": billable, "rate_minor": row["rate"], "amount_exact": str(exact)}
    # Round cumulative actual usage once per term, independent of SSE chunks,
    # request sizes or how the tenant divides usage into many small calls.
    previous_exact = db.scalar(
        select(func.coalesce(func.sum(BillingReservation.overage_amount_exact), 0)).where(
            BillingReservation.tenant_id == reservation.tenant_id,
            BillingReservation.subscription_id == reservation.subscription_id,
            BillingReservation.overage_currency == reservation.overage_currency,
            BillingReservation.overage_wallet_mode == reservation.overage_wallet_mode,
        )
    )
    exact_amount = sum(charges, Decimal(0))
    amount = round_invoice_minor([previous_exact, exact_amount]) - round_invoice_minor(
        [previous_exact]
    )
    reservation.overage_amount_exact = exact_amount
    if amount > reservation.overage_hold_minor:
        raise RuntimeError("settled overage exceeds authorized hold")
    if amount:
        post_transaction(
            db,
            tenant_id=reservation.tenant_id,
            currency=reservation.overage_currency,
            kind="usage_overage",
            reference_id=res_id,
            idempotency_key=f"{reservation.overage_wallet_mode}-overage:{res_id}",
            mode=reservation.overage_wallet_mode,
            positive_account="usage",
            negative_account="wallet",
            amount_minor=amount,
            metadata={
                "subscription_id": str(reservation.subscription_id),
                "plan_id": str(reservation.plan_id),
                "currency_exponent": db.get(BillingPlan, reservation.plan_id).currency_exponent,
                "resources": details,
                "usage_record_id": str(usage_record.id),
                "price_version_id": str(reservation.price_version_id)
                if reservation.price_version_id
                else None,
            },
        )
    reservation.overage_charged_minor = amount
    reservation.overage_hold_minor = 0
