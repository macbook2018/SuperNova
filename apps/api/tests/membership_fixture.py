from datetime import UTC, datetime, timedelta
from uuid import UUID

from app.models.billing import BillingPlan, TenantSubscription
from sqlalchemy import select


def grant_test_membership(db, tenant_id):
    plan = db.scalar(select(BillingPlan).where(BillingPlan.code == "fixture-member"))
    if plan is None:
        plan = BillingPlan(
            code="fixture-member",
            revision=1,
            name="Fixture membership",
            billing_interval="month",
            currency="CNY",
            subscription_price_minor=8900,
            status="active",
        )
        db.add(plan)
        db.flush()
    now = datetime.now(UTC)
    db.add(
        TenantSubscription(
            tenant_id=UUID(tenant_id),
            plan_id=plan.id,
            status="granted",
            current_period_start=now,
            current_period_end=now + timedelta(days=30),
        )
    )
    db.commit()
