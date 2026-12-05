"""Platform-managed subscription terms for a user's selected workspace."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID, uuid5

from fastapi import APIRouter, Header, HTTPException
from pydantic import AwareDatetime, BaseModel, ConfigDict, StringConstraints
from sqlalchemy import and_, func, select

from app.api.deps import CurrentPrincipal, DatabaseSession
from app.api.platform_admin import record_platform_audit, require_platform_permission
from app.billing.commercial import (
    current_subscription_statuses,
    latest_subscription_term,
    subscription_period_end,
)
from app.billing.entitlements import _subscription_read
from app.billing.pricing import plan_is_effective
from app.models.billing import BillingPlan, TenantBillingPolicy, TenantSubscription
from app.models.identity import Tenant, TenantMembership, User
from app.models.platform_rbac import PlatformAdminAuditLog
from app.schemas.billing import TenantSubscriptionRead

router = APIRouter(prefix="/admin/billing/users", tags=["套餐与订阅"])
GRANT_ACTION = "platform.billing.membership.grant"


class MembershipGrant(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    plan_id: UUID
    expires_at: AwareDatetime | None = None
    reason: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)] = ""


class GrantWorkspace(BaseModel):
    id: UUID
    name: str
    term_ends_at: datetime | None


def _eligible_workspaces(user_id: UUID):
    return (
        select(Tenant)
        .join(TenantMembership, TenantMembership.tenant_id == Tenant.id)
        .join(User, User.id == TenantMembership.user_id)
        .where(
            User.id == user_id,
            User.status == "active",
            TenantMembership.status == "active",
            Tenant.status == "active",
        )
    )


def _require_grant_access(principal):
    require_platform_permission(principal, "platform.users.read")
    require_platform_permission(principal, "platform.billing.manage")


def _utc(value: datetime) -> datetime:
    return value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)


@router.get("/{user_id}/membership", response_model=list[GrantWorkspace])
def list_grant_workspaces(user_id: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    _require_grant_access(principal)
    ends = func.max(TenantSubscription.current_period_end).label("term_ends_at")
    rows = db.execute(
        _eligible_workspaces(user_id)
        .outerjoin(
            TenantSubscription,
            and_(
                TenantSubscription.tenant_id == Tenant.id,
                TenantSubscription.status.in_(current_subscription_statuses()),
                TenantSubscription.current_period_end > datetime.now(UTC),
            ),
        )
        .with_only_columns(Tenant.id, Tenant.name, ends)
        .group_by(Tenant.id, Tenant.name)
        .order_by(Tenant.name, Tenant.id)
    ).all()
    return [
        GrantWorkspace(
            id=row.id,
            name=row.name,
            term_ends_at=_utc(row.term_ends_at) if row.term_ends_at else None,
        )
        for row in rows
    ]


@router.post("/{user_id}/membership", response_model=TenantSubscriptionRead, status_code=201)
def grant_membership(
    user_id: UUID,
    payload: MembershipGrant,
    principal: CurrentPrincipal,
    db: DatabaseSession,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
    request_id: Annotated[str | None, Header(alias="X-Request-ID")] = None,
):
    _require_grant_access(principal)
    tenant = db.scalar(
        _eligible_workspaces(user_id).where(Tenant.id == payload.tenant_id).with_for_update()
    )
    if tenant is None:
        raise HTTPException(404, detail="该用户没有所选的有效工作空间")
    grant_id = uuid5(tenant.id, f"membership:{user_id}:{idempotency_key}")
    expires = _utc(payload.expires_at) if payload.expires_at else None
    requested_expiry = expires.isoformat() if expires else None
    prior = db.get(TenantSubscription, grant_id)
    if prior:
        audit = db.scalar(
            select(PlatformAdminAuditLog).where(
                PlatformAdminAuditLog.target_user_id == user_id,
                PlatformAdminAuditLog.action == GRANT_ACTION,
                PlatformAdminAuditLog.resource_id == str(grant_id),
            )
        )
        if (
            prior.plan_id != payload.plan_id
            or not audit
            or audit.details.get("requested_expiry") != requested_expiry
            or (audit.reason or "") != payload.reason
        ):
            raise HTTPException(409, detail="同一开通请求的参数已变更")
        return _subscription_read(prior, db.get(BillingPlan, prior.plan_id))

    now = datetime.now(UTC)
    plan = db.get(BillingPlan, payload.plan_id)
    if plan is None or not plan_is_effective(plan, now):
        raise HTTPException(409, detail="请选择已生效的已发布套餐")
    policy = db.get(TenantBillingPolicy, tenant.id)
    if policy and policy.currency != plan.currency:
        raise HTTPException(409, detail="套餐币种与工作空间结算币种不一致")
    last = latest_subscription_term(db, tenant.id, now)
    if plan.admin_only and (last or expires):
        raise HTTPException(409, detail="试用有效期为 24 小时，仅限未开通套餐的工作空间")
    if last and db.get(BillingPlan, last.plan_id).admin_only:
        last.status = "expired"
        last = None
    start = _utc(last.current_period_end) if last else now
    end = expires or subscription_period_end(start, plan.billing_interval)
    if end <= start:
        raise HTTPException(422, detail="到期时间必须晚于本次会员生效时间")

    term = TenantSubscription(
        id=grant_id,
        tenant_id=tenant.id,
        plan_id=plan.id,
        status="trialing" if plan.admin_only else "granted",
        current_period_start=start,
        current_period_end=end,
    )
    db.add(term)
    if policy is None:
        db.add(
            TenantBillingPolicy(
                tenant_id=tenant.id, currency=plan.currency, legacy_byok_compatible=False
            )
        )
    record_platform_audit(
        db,
        actor_user_id=principal.user.id,
        target_user_id=user_id,
        action=GRANT_ACTION,
        resource_type="tenant_subscription",
        resource_id=str(grant_id),
        reason=payload.reason or None,
        request_id=request_id,
        details={
            "tenant_id": str(tenant.id),
            "plan_id": str(plan.id),
            "starts_at": start.isoformat(),
            "expires_at": end.isoformat(),
            "requested_expiry": requested_expiry,
        },
    )
    db.commit()
    return _subscription_read(term, plan)
