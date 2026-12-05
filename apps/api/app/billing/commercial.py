"""Test merchant entitlement terms and prospective prepaid overage authorization."""

from calendar import monthrange
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing.payment_provider import simulator_enabled, wallet_mode
from app.billing.pricing import plan_is_effective
from app.core.config import get_settings
from app.models.billing import (
    BillingAuditEvent,
    BillingPlan,
    BillingReservation,
    TenantBillingPolicy,
    TenantSubscription,
)
from app.models.identity import Tenant

BILLABLE_RESOURCES = {
    "ai_points",
    "api_requests",
    "platform_model_requests",
    "platform_input_tokens",
    "platform_output_tokens",
}


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def _error(status: int, code: str, message: str) -> HTTPException:
    return HTTPException(status, {"code": code, "message": message})


def current_subscription_statuses() -> tuple[str, ...]:
    if simulator_enabled():
        return ("active", "trialing", "granted", "sandbox")
    return ("active", "trialing", "granted", "wechat_paid", "alipay_paid")


def _lock_tenant(db: Session, tenant_id: UUID):
    if db.scalar(select(Tenant.id).where(Tenant.id == tenant_id).with_for_update()) is None:
        raise _error(404, "tenant_not_found", "工作空间不存在")


def latest_subscription_term(db: Session, tenant_id: UUID, now: datetime):
    return db.scalar(
        select(TenantSubscription)
        .where(
            TenantSubscription.tenant_id == tenant_id,
            TenantSubscription.status.in_(current_subscription_statuses()),
            TenantSubscription.current_period_end > now,
        )
        .order_by(TenantSubscription.current_period_end.desc())
    )


def _add_months(start: datetime, count: int) -> datetime:
    months = start.year * 12 + start.month - 1 + count
    year, month = divmod(months, 12)
    day = min(start.day, monthrange(year, month + 1)[1])
    return start.replace(year=year, month=month + 1, day=day)


def subscription_period_end(start: datetime, interval: str) -> datetime:
    if interval == "day":
        return start + timedelta(days=1)
    return _add_months(start, 12 if interval == "year" else 1)


def allowance_window(subscription, monthly: bool, now: datetime):
    start, end = map(_aware, (subscription.current_period_start, subscription.current_period_end))
    if not monthly:
        return start, end
    offset = (now.year - start.year) * 12 + now.month - start.month
    if _add_months(start, offset) > now:
        offset -= 1
    return _add_months(start, offset), min(_add_months(start, offset + 1), end)


def ai_points(prompt: int, completion: int) -> int:
    return prompt + 4 * completion


def quote_subscription(db: Session, tenant_id: UUID, kind: str, plan_id: UUID):
    now = datetime.now(UTC)
    plan = db.get(BillingPlan, plan_id)
    if plan is None or plan.admin_only or not plan_is_effective(plan, now):
        raise _error(409, "plan_unavailable", "请选择已生效的已发布套餐版本")
    policy = db.get(TenantBillingPolicy, tenant_id)
    if policy and policy.currency != plan.currency:
        raise _error(409, "currency_mismatch", "套餐币种与工作空间结算币种不一致")
    last = latest_subscription_term(db, tenant_id, now)
    if last and db.get(BillingPlan, last.plan_id).admin_only:
        last = None
    if kind == "purchase":
        if last:
            raise _error(409, "subscription_exists", "已有已付套餐，请选择续费或变更套餐")
    elif kind in {"renew", "upgrade", "downgrade"}:
        valid = renewable_term_statuses(wallet_mode() == "live")
        if not last or last.status not in valid:
            raise _error(409, "sandbox_subscription_required", "请先购买当前渠道的套餐")
        previous = db.get(BillingPlan, last.plan_id)
        old_months = 12 if previous.billing_interval == "year" else 1
        new_months = 12 if plan.billing_interval == "year" else 1
        price_difference = (
            plan.subscription_price_minor * old_months
            - previous.subscription_price_minor * new_months
        )
        if (
            (kind == "renew" and plan.id != previous.id)
            or (kind == "upgrade" and price_difference <= 0)
            or (kind == "downgrade" and price_difference >= 0)
        ):
            raise _error(409, "invalid_plan_transition", "所选套餐与订单类型不符")
    else:
        raise _error(422, "invalid_subscription_action", "不支持的套餐订单类型")
    return (
        plan.subscription_price_minor,
        plan.currency,
        {
            "plan_id": str(plan.id),
            "plan_code": plan.code,
            "revision": plan.revision,
            "billing_interval": plan.billing_interval,
            "previous_term_id": str(last.id) if last else None,
            "starts_at": _aware(last.current_period_end).isoformat() if last else None,
            "price_minor": plan.subscription_price_minor,
        },
    )


def renewable_term_statuses(live: bool) -> set[str]:
    return {"granted", "wechat_paid", "alipay_paid"} if live else {"granted", "sandbox"}


def subscription_term_conflicts(db: Session, order, now: datetime) -> bool:
    last = latest_subscription_term(db, order.tenant_id, now)
    anchor = order.pricing_snapshot.get("previous_term_id")
    if not anchor:
        return last is not None and not db.get(BillingPlan, last.plan_id).admin_only
    previous = db.get(TenantSubscription, UUID(anchor))
    live = getattr(order, "provider", "") in {"wechat_native", "alipay_page"}
    valid = renewable_term_statuses(live)
    return (
        previous is None or previous.status not in valid
        or (last is not None and last.id != previous.id)
    )


def apply_subscription_payment(db: Session, order):
    if order.subscription_id:
        return
    now = datetime.now(UTC)
    snap = order.pricing_snapshot
    if subscription_term_conflicts(db, order, now):
        order.pricing_snapshot = {**snap, "benefit_status": "conflict"}
        db.add(
            BillingAuditEvent(
                tenant_id=order.tenant_id,
                action="paid_term_conflict",
                subject_type="payment_order",
                subject_id=str(order.id),
                reason="到账时已有不同套餐周期，保留收款并等待退款核对",
                metadata_json={},
            )
        )
        return
    last = latest_subscription_term(db, order.tenant_id, now)
    if last and db.get(BillingPlan, last.plan_id).admin_only:
        last.status = "expired"
    start = now
    if snap.get("previous_term_id"):
        start = max(now, datetime.fromisoformat(snap["starts_at"]))
    term = TenantSubscription(
        tenant_id=order.tenant_id,
        plan_id=order.plan_id,
        status={"wechat_native": "wechat_paid", "alipay_page": "alipay_paid"}.get(
            getattr(order, "provider", ""), "sandbox"
        ),
        current_period_start=start,
        current_period_end=subscription_period_end(start, snap["billing_interval"]),
    )
    db.add(term)
    db.flush()
    order.subscription_id = term.id
    order.pricing_snapshot = {**snap, "benefit_status": "applied", "starts_at": start.isoformat()}
    if db.get(TenantBillingPolicy, order.tenant_id) is None:
        db.add(
            TenantBillingPolicy(
                tenant_id=order.tenant_id, currency=order.currency, legacy_byok_compatible=False
            )
        )


def apply_subscription_refund(db: Session, order, refund):
    if order.refunded_minor == order.amount_minor and order.subscription_id:
        term = db.get(TenantSubscription, order.subscription_id)
        if term and term.tenant_id == order.tenant_id and term.status in {
            "sandbox", "wechat_paid", "alipay_paid"
        }:
            term.status = "refunded"
            order.pricing_snapshot = {**order.pricing_snapshot, "benefit_status": "revoked"}


def cancel_subscription(db: Session, tenant_id: UUID, *, actor_user_id: UUID) -> TenantSubscription:
    _lock_tenant(db, tenant_id)
    now = datetime.now(UTC)
    term = latest_subscription_term(db, tenant_id, now)
    if not term or term.status != "sandbox" or not simulator_enabled():
        raise _error(409, "sandbox_subscription_required", "没有可取消的测试套餐")
    if not term.cancel_at_period_end:
        term.cancel_at_period_end = True
        db.add(
            BillingAuditEvent(
                tenant_id=tenant_id,
                actor_user_id=actor_user_id,
                action="cancel_at_period_end",
                subject_type="subscription",
                subject_id=str(term.id),
                reason="租户取消订阅，权益保留至已付周期末",
                metadata_json={},
            )
        )
    return term


def overage_collection_available() -> bool:
    settings = get_settings()
    if settings.wechat_native_enabled or settings.alipay_page_enabled:
        return True
    start = settings.billing_sandbox_overage_effective_at
    return (
        simulator_enabled()
        and settings.billing_sandbox_overage_enabled
        and start is not None
        and start.tzinfo is not None
        and start <= datetime.now(UTC)
    )


def set_overage_policy(
    db: Session,
    tenant_id: UUID,
    *,
    enabled: bool,
    budget_minor: int,
    resource_codes: list[str],
    actor_user_id: UUID,
) -> TenantBillingPolicy:
    _lock_tenant(db, tenant_id)
    if (
        budget_minor < 0
        or budget_minor > 2**63 - 1
        or set(resource_codes) - BILLABLE_RESOURCES
        or (enabled and (not resource_codes or not budget_minor))
    ):
        raise _error(422, "invalid_overage_policy", "开启超额须指定收费资源和正数周期上限")
    if enabled and not overage_collection_available():
        raise _error(409, "sandbox_overage_disabled", "超额计费尚未启用或未到生效时间")
    policy = db.get(TenantBillingPolicy, tenant_id)
    if policy is None:
        policy = TenantBillingPolicy(tenant_id=tenant_id, legacy_byok_compatible=False)
        db.add(policy)
    codes = sorted(set(resource_codes))
    if (policy.overage_wallet_mode, policy.overage_enabled, policy.overage_budget_minor,
        policy.overage_resource_codes) == (
        wallet_mode(),
        enabled,
        budget_minor,
        codes,
    ):
        return policy
    if enabled:
        committed = db.execute(
            select(
                BillingReservation.subscription_id,
                func.sum(
                    BillingReservation.overage_charged_minor + BillingReservation.overage_hold_minor
                ),
            )
            .where(
                BillingReservation.tenant_id == tenant_id,
                BillingReservation.period_end > datetime.now(UTC),
                BillingReservation.overage_wallet_mode == wallet_mode(),
            )
            .group_by(BillingReservation.subscription_id, BillingReservation.period_start)
        )
        if any(total > budget_minor for _, total in committed):
            raise _error(409, "overage_cap_below_committed", "新上限低于本期已扣和已预留金额")
    policy.overage_wallet_mode = wallet_mode()
    policy.overage_enabled = enabled
    policy.overage_budget_minor = budget_minor
    policy.overage_resource_codes = codes
    policy.overage_effective_at = datetime.now(UTC)
    db.add(
        BillingAuditEvent(
            tenant_id=tenant_id,
            actor_user_id=actor_user_id,
            action=f"{wallet_mode()}_overage_consent",
            subject_type="tenant_billing_policy",
            subject_id=str(tenant_id),
            reason="租户更新超额授权",
            metadata_json={
                "enabled": enabled,
                "budget_minor": budget_minor,
                "resources": codes,
                "effective_at": policy.overage_effective_at.isoformat(),
            },
        )
    )
    return policy


def prepaid_resource_allowed(policy, subscription, entitlement) -> bool:
    return (
        policy is not None
        and policy.overage_wallet_mode == wallet_mode()
        and (
            subscription.status == "sandbox" and wallet_mode() == "sandbox"
            or subscription.status in {
                "wechat_paid", "alipay_paid", "active", "trialing", "granted"
            }
            and wallet_mode() == "live" and entitlement.resource_code == "ai_points"
        )
        and policy.overage_enabled
        and policy.overage_effective_at is not None
        and _aware(policy.overage_effective_at) <= datetime.now(UTC)
        and entitlement.overage_behavior == "prepaid"
        and entitlement.resource_code in (policy.overage_resource_codes or ())
        and overage_collection_available()
    )


def held_wallet_minor(db: Session, tenant_id: UUID, currency: str, mode: str | None = None) -> int:
    return int(
        db.scalar(
            select(func.coalesce(func.sum(BillingReservation.overage_hold_minor), 0)).where(
                BillingReservation.tenant_id == tenant_id,
                BillingReservation.overage_currency == currency,
                BillingReservation.overage_wallet_mode == (mode or wallet_mode()),
                BillingReservation.state.in_(("held", "unknown")),
            )
        )
    )
