from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.billing.commercial import (
    _lock_tenant,
    allowance_window,
    current_subscription_statuses,
    prepaid_resource_allowed,
)
from app.models.billing import (
    BillingPlan,
    BillingPlanEntitlement,
    BillingReservation,
    BillingReservationItem,
    BillingUsageEvent,
    TenantBillingPolicy,
    TenantSubscription,
)
from app.models.catalog import Persona
from app.models.usage import UsageRecord
from app.schemas.billing import (
    BillingEntitlementsRead,
    BillingResourceUsageRead,
    TenantSubscriptionRead,
)


def _aware(value: datetime) -> datetime:
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def get_current_subscription(
    db: Session,
    tenant_id: UUID,
    now: datetime | None = None,
) -> tuple[TenantSubscription, BillingPlan] | None:
    current = now or datetime.now(UTC)
    row = db.execute(
        select(TenantSubscription, BillingPlan)
        .join(BillingPlan, BillingPlan.id == TenantSubscription.plan_id)
        .where(
            TenantSubscription.tenant_id == tenant_id,
            TenantSubscription.status.in_(current_subscription_statuses()),
            TenantSubscription.current_period_start <= current,
            TenantSubscription.current_period_end > current,
        )
        .order_by(TenantSubscription.created_at.desc())
    ).first()
    return (row[0], row[1]) if row else None


def _subscription_read(
    subscription: TenantSubscription,
    plan: BillingPlan,
) -> TenantSubscriptionRead:
    return TenantSubscriptionRead(
        id=subscription.id,
        tenant_id=subscription.tenant_id,
        plan_id=plan.id,
        plan_code=plan.code,
        plan_name=plan.name,
        status=subscription.status,
        current_period_start=_aware(subscription.current_period_start),
        current_period_end=_aware(subscription.current_period_end),
        cancel_at_period_end=subscription.cancel_at_period_end,
        created_at=subscription.created_at,
    )


def _period_usage(
    db: Session,
    tenant_id: UUID,
    start: datetime,
    end: datetime,
    resource_code: str,
    *,
    sandbox_term: UUID | None = None,
) -> int:
    if resource_code == "persona_slots":
        return db.scalar(select(func.count(Persona.id)).where(Persona.tenant_id == tenant_id))
    if resource_code == "trial_tokens":
        # Actual chat usage also includes calls admitted under the former round quota.
        return int(db.scalar(
            select(func.coalesce(
                func.sum(UsageRecord.prompt_tokens + UsageRecord.completion_tokens), 0
            ))
            .join(BillingReservation, BillingReservation.usage_record_id == UsageRecord.id)
            .where(BillingReservation.tenant_id == tenant_id,
                   BillingReservation.subscription_id == sandbox_term,
                   UsageRecord.request_type == "chat")
        ))
    if resource_code == "ai_points":
        return int(db.scalar(
            select(func.coalesce(func.sum(BillingReservationItem.consumed_units), 0))
            .join(
                BillingReservation,
                BillingReservation.id == BillingReservationItem.reservation_id,
            )
            .where(
                BillingReservation.tenant_id == tenant_id,
                BillingReservation.subscription_id == sandbox_term,
                BillingReservation.period_start == start,
                BillingReservation.period_end == end,
                BillingReservationItem.resource_code == resource_code,
            )
        ))
    if sandbox_term is not None:
        # A late completion belongs to the term that admitted the request.
        return int(db.scalar(
            select(func.coalesce(func.sum(BillingUsageEvent.quantity_units), 0))
            .join(BillingReservation, BillingReservation.id == BillingUsageEvent.reservation_id)
            .where(
                BillingReservation.tenant_id == tenant_id,
                BillingReservation.subscription_id == sandbox_term,
                BillingUsageEvent.resource_code == resource_code,
            )
        ))
    base = (
        UsageRecord.tenant_id == tenant_id,
        UsageRecord.created_at >= start,
        UsageRecord.created_at < end,
    )
    if resource_code == "api_requests":
        value = db.scalar(select(func.count(UsageRecord.id)).where(*base))
    elif resource_code == "platform_model_requests":
        value = db.scalar(
            select(func.count(UsageRecord.id)).where(
                *base, UsageRecord.model_source == "platform"
            )
        )
    elif resource_code == "platform_input_tokens":
        value = db.scalar(
            select(func.coalesce(func.sum(UsageRecord.prompt_tokens), 0)).where(
                *base,
                UsageRecord.model_source == "platform",
            )
        )
    elif resource_code == "platform_output_tokens":
        value = db.scalar(
            select(func.coalesce(func.sum(UsageRecord.completion_tokens), 0)).where(
                *base,
                UsageRecord.model_source == "platform",
            )
        )
    else:
        value = 0
    return int(value or 0)


def _reserved_usage(
    db: Session,
    *,
    tenant_id: UUID,
    subscription_id: UUID,
    period_start: datetime,
    period_end: datetime,
    resource_code: str,
) -> int:
    value = db.scalar(
        select(func.coalesce(func.sum(BillingReservationItem.reserved_units), 0))
        .join(
            BillingReservation,
            BillingReservation.id == BillingReservationItem.reservation_id,
        )
        .where(
            BillingReservation.tenant_id == tenant_id,
            BillingReservation.subscription_id == subscription_id,
            BillingReservation.period_start == period_start,
            BillingReservation.period_end == period_end,
            BillingReservation.state.in_(("held", "unknown")),
            BillingReservationItem.resource_code == resource_code,
            BillingReservationItem.state.in_(("held", "unknown")),
        )
    )
    return int(value or 0)


def _effective_limit(entitlement: BillingPlanEntitlement) -> int:
    # Baseline allowance before any separately authorized prepaid overage.
    if entitlement.hard_limit_units is None:
        return entitlement.included_units
    return min(entitlement.included_units, entitlement.hard_limit_units)


def _entitlement_map(db: Session, plan_id: UUID) -> dict[str, BillingPlanEntitlement]:
    rows = db.scalars(
        select(BillingPlanEntitlement).where(BillingPlanEntitlement.plan_id == plan_id)
    ).all()
    return {item.resource_code: item for item in rows}


def require_current_subscription(db: Session, tenant_id: UUID):
    current = get_current_subscription(db, tenant_id)
    if current is None or current[1].status != "active":
        raise HTTPException(403, {
            "code": "subscription_required",
            "message": "当前工作空间没有有效套餐，请开通套餐或联系管理员。",
        })
    return current


def check_trial_tokens(db: Session, tenant_id: UUID) -> None:
    term, plan = require_current_subscription(db, tenant_id)
    if not plan.admin_only:
        return
    item = _entitlement_map(db, plan.id)["trial_tokens"]
    start, end = term.current_period_start, term.current_period_end
    used = _period_usage(db, tenant_id, start, end, "trial_tokens", sandbox_term=term.id)
    held = _reserved_usage(db, tenant_id=tenant_id, subscription_id=term.id,
                           period_start=start, period_end=end, resource_code="trial_tokens")
    if used + held >= _effective_limit(item):
        raise HTTPException(429, {"code": "quota_exceeded",
                                  "message": "试用 Token 已用完或正在使用，请稍后重试或开通套餐。"})


def check_persona_capacity(db: Session, tenant_id: UUID) -> None:
    _lock_tenant(db, tenant_id)
    _, plan = require_current_subscription(db, tenant_id)
    slot = _entitlement_map(db, plan.id).get("persona_slots")
    if slot is not None:
        used = db.scalar(select(func.count(Persona.id)).where(Persona.tenant_id == tenant_id))
        if used >= slot.included_units:
            raise HTTPException(409, {
                "code": "persona_limit_reached",
                "message": f"当前套餐最多可创建 {slot.included_units} 个助手",
            })


def build_entitlement_snapshot(db: Session, tenant_id: UUID) -> BillingEntitlementsRead:
    policy = db.get(TenantBillingPolicy, tenant_id)
    now = datetime.now(UTC)
    current = get_current_subscription(db, tenant_id, now)
    if current is None:
        return BillingEntitlementsRead(
            legacy_unmetered=False,
            subscription=None,
            resources=[],
        )
    subscription, plan = current
    entitlements = _entitlement_map(db, plan.id)
    start, end = allowance_window(subscription, "ai_points" in entitlements, now)
    resources = []
    for code, item in sorted(entitlements.items()):
        used = _period_usage(
            db,
            tenant_id,
            start,
            end,
            code,
            sandbox_term=(
                subscription.id
                if subscription.status == "sandbox" or code in {"ai_points", "trial_tokens"}
                else None
            ),
        )
        reserved = _reserved_usage(
            db,
            tenant_id=tenant_id,
            subscription_id=subscription.id,
            period_start=start,
            period_end=end,
            resource_code=code,
        )
        limit = _effective_limit(item)
        resources.append(
            BillingResourceUsageRead(
                resource_code=code,
                unit=item.unit,
                included_units=item.included_units,
                hard_limit_units=item.hard_limit_units,
                used_units=used,
                reserved_units=reserved,
                remaining_units=max(0, limit - used - reserved),
                overage_behavior=(
                    "prepaid" if prepaid_resource_allowed(policy, subscription, item) else "block"
                ),
            )
        )
    return BillingEntitlementsRead(
        legacy_unmetered=False,
        subscription=_subscription_read(subscription, plan),
        resources=resources,
    )


def check_gateway_entitlements(
    db: Session,
    *,
    tenant_id: UUID,
    model_source: str,
    max_output_tokens: int,
) -> None:
    policy = db.get(TenantBillingPolicy, tenant_id)
    now = datetime.now(UTC)
    subscription, plan = require_current_subscription(db, tenant_id)
    entitlements = _entitlement_map(db, plan.id)
    start, end = allowance_window(subscription, "ai_points" in entitlements, now)
    required = ["api_requests"]
    if model_source == "platform":
        required.extend(
            ["platform_model_requests", "platform_input_tokens", "platform_output_tokens"]
        )
    if "ai_points" in entitlements:
        required = ["ai_points"] if model_source == "platform" else []
    if "trial_tokens" in entitlements:
        required = ["trial_tokens"]
    for code in required:
        item = entitlements.get(code)
        if item is None:
            raise HTTPException(
                status_code=403,
                detail={
                    "code": "entitlement_not_configured",
                    "message": f"当前套餐未配置所需资源权益：{code}",
                },
            )
        used = _period_usage(
            db,
            tenant_id,
            start,
            end,
            code,
            sandbox_term=(
                subscription.id
                if subscription.status == "sandbox" or code in {"ai_points", "trial_tokens"}
                else None
            ),
        )
        limit = _effective_limit(item)
        requested = max_output_tokens if code == "platform_output_tokens" else 0
        if prepaid_resource_allowed(policy, subscription, item):
            if item.hard_limit_units is None:
                continue
            limit = item.hard_limit_units
        if used >= limit or (requested and used + requested > limit):
            raise HTTPException(
                status_code=429,
                detail={
                    "code": "quota_exceeded",
                    "message": (
                        f"套餐资源额度不足：{code}。"
                        "当前阶段不支持超额结算，请升级套餐或等待额度重置"
                    ),
                },
            )
