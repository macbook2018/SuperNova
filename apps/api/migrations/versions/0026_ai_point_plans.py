"""Publish the four CNY subscriptions with monthly AI points and persona capacity."""

from decimal import Decimal
from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa
from alembic import op

revision = "0026_ai_point_plans"
down_revision = "0025_merge_finance_channels"
branch_labels = None
depends_on = None


plans = (
    ("standard-month", "标准版", "month", 8900, 2, 8_000_000),
    ("standard-year", "标准版", "year", 29900, 2, 2_500_000),
    ("pro-month", "专业版", "month", 19900, 10, 24_000_000),
    ("pro-year", "专业版", "year", 79900, 10, 8_000_000),
)


def plan_id(code):
    return uuid5(NAMESPACE_URL, "supernova/billing/ai-points/v1/" + code)


def billing_tables(db):
    metadata = sa.MetaData()
    table = sa.Table(
        "billing_plans", metadata, sa.Column("id", sa.Uuid, primary_key=True), autoload_with=db
    )
    entitlements = sa.Table(
        "billing_plan_entitlements",
        metadata,
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column("plan_id", sa.Uuid),
        autoload_with=db,
    )
    return table, entitlements


def upgrade():
    db = op.get_bind()
    table, entitlements = billing_tables(db)
    for code, name, interval, price, slots, points in plans:
        identifier = plan_id(code)
        db.execute(
            table.insert().values(
                id=identifier,
                code="ai-" + code,
                revision=1,
                name=name,
                status="active",
                billing_interval=interval,
                subscription_price_minor=price,
                currency="CNY",
                minor_unit_exponent=2,
                effective_from=sa.func.now(),
            )
        )
        for resource, unit, quantity, rate in (
            ("persona_slots", "个", slots, Decimal(0)),
            ("ai_points", "点", points, Decimal("0.0008")),
        ):
            db.execute(
                entitlements.insert().values(
                    id=uuid5(identifier, resource),
                    plan_id=identifier,
                    resource_code=resource,
                    unit=unit,
                    included_units=quantity,
                    hard_limit_units=None if rate else quantity,
                    overage_rate_minor_per_unit=rate,
                    overage_behavior="prepaid" if rate else "block",
                )
            )


def downgrade():
    # Referenced plans are protected by foreign keys; a failed downgrade rolls back atomically.
    db = op.get_bind()
    table, entitlements = billing_tables(db)
    ids = [plan_id(code) for code, *_ in plans]
    db.execute(entitlements.delete().where(entitlements.c.plan_id.in_(ids)))
    db.execute(table.delete().where(table.c.id.in_(ids)))
