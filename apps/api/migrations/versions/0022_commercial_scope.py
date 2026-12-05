"""Snapshot prospective sandbox overage consent, version dates and wallet holds."""

import sqlalchemy as sa
from alembic import op

revision = "0022_commercial_scope"
down_revision = "0021_payment_orders"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("billing_plans", sa.Column("effective_from", sa.DateTime(timezone=True)))
    op.add_column("billing_plans", sa.Column("effective_until", sa.DateTime(timezone=True)))
    op.add_column("billing_plans", sa.Column("minor_unit_exponent", sa.Integer()))
    # Freeze the Phase 5C currency convention for every historical plan revision.
    op.execute("""
        UPDATE billing_plans SET effective_from = created_at, minor_unit_exponent = CASE
          WHEN currency IN ('BIF','CLP','DJF','GNF','ISK','JPY','KMF','KRW','PYG',
                            'RWF','UGX','UYI','VND','VUV','XAF','XOF','XPF') THEN 0
          WHEN currency IN ('BHD','IQD','JOD','KWD','LYD','OMR','TND') THEN 3
          WHEN currency IN ('CLF','UYW') THEN 4 ELSE 2 END
    """)
    op.create_check_constraint(
        "ck_plan_minor_unit_exponent", "billing_plans", "minor_unit_exponent BETWEEN 0 AND 4"
    )
    op.create_check_constraint(
        "ck_plan_sales_window", "billing_plans", "effective_until > effective_from"
    )
    op.add_column(
        "tenant_billing_policies",
        sa.Column(
            "legacy_byok_compatible", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
    )
    op.add_column("tenant_billing_policies", sa.Column("overage_resource_codes", sa.JSON()))
    op.add_column(
        "tenant_billing_policies", sa.Column("overage_effective_at", sa.DateTime(timezone=True))
    )
    op.add_column(
        "billing_reservations", sa.Column("overage_authorized_at", sa.DateTime(timezone=True))
    )
    op.add_column(
        "billing_reservations",
        sa.Column("overage_amount_exact", sa.Numeric(38, 14), nullable=False, server_default="0"),
    )
    op.add_column("billing_reservations", sa.Column("overage_snapshot", sa.JSON()))
    op.add_column("billing_reservations", sa.Column("overage_currency", sa.String(3)))
    for column in ("overage_hold_minor", "overage_charged_minor"):
        op.add_column(
            "billing_reservations",
            sa.Column(column, sa.BigInteger(), nullable=False, server_default="0"),
        )


def downgrade():
    for column in (
        "overage_charged_minor",
        "overage_hold_minor",
        "overage_currency",
        "overage_snapshot",
        "overage_authorized_at",
        "overage_amount_exact",
    ):
        op.drop_column("billing_reservations", column)
    op.drop_column("tenant_billing_policies", "legacy_byok_compatible")
    op.drop_column("tenant_billing_policies", "overage_effective_at")
    op.drop_column("tenant_billing_policies", "overage_resource_codes")
    op.drop_constraint("ck_plan_sales_window", "billing_plans", type_="check")
    op.drop_constraint("ck_plan_minor_unit_exponent", "billing_plans", type_="check")
    for column in ("minor_unit_exponent", "effective_until", "effective_from"):
        op.drop_column("billing_plans", column)
