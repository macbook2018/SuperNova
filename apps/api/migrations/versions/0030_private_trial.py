"""Admin-granted 24-hour trial with one assistant and 30 chat rounds."""

from uuid import NAMESPACE_URL, uuid5

import sqlalchemy as sa
from alembic import op

revision = "0030_private_trial"
down_revision = "0029_refund_reviews"
branch_labels = None
depends_on = None

TRIAL_ID = uuid5(NAMESPACE_URL, "supernova/billing/private-day-trial/v1")


def upgrade():
    op.add_column(
        "billing_plans",
        sa.Column("admin_only", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.drop_constraint("ck_billing_plan_interval", "billing_plans", type_="check")
    op.create_check_constraint(
        "ck_billing_plan_interval", "billing_plans", "billing_interval IN ('day', 'month', 'year')"
    )
    db = op.get_bind()
    meta = sa.MetaData()
    plans = sa.Table("billing_plans", meta, autoload_with=db)
    rights = sa.Table("billing_plan_entitlements", meta, autoload_with=db)
    db.execute(
        plans.insert().values(
            id=TRIAL_ID,
            code="admin-trial-day",
            revision=1,
            name="1 天试用套餐",
            status="active",
            billing_interval="day",
            admin_only=True,
            currency="CNY",
            subscription_price_minor=0,
            minor_unit_exponent=2,
            effective_from=sa.func.now(),
        )
    )
    for code, unit, cap in [("persona_slots", "个", 1), ("chat_rounds", "轮", 30)]:
        db.execute(
            rights.insert().values(
                id=uuid5(TRIAL_ID, code),
                plan_id=TRIAL_ID,
                resource_code=code,
                unit=unit,
                included_units=cap,
                hard_limit_units=cap,
                overage_rate_minor_per_unit=0,
                overage_behavior="block",
            )
        )


def downgrade():
    db = op.get_bind()
    meta = sa.MetaData()
    rights = sa.Table("billing_plan_entitlements", meta, autoload_with=db)
    plans = sa.Table("billing_plans", meta, autoload_with=db)
    db.execute(rights.delete().where(rights.c.plan_id == TRIAL_ID))
    db.execute(plans.delete().where(plans.c.id == TRIAL_ID))
    op.drop_constraint("ck_billing_plan_interval", "billing_plans", type_="check")
    op.create_check_constraint(
        "ck_billing_plan_interval", "billing_plans", "billing_interval IN ('month', 'year')"
    )
    op.drop_column("billing_plans", "admin_only")
