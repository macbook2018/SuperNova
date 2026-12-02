"""Keep real wallet authorizations and reservations separate from test funds."""

import sqlalchemy as sa
from alembic import op

revision = "0027_live_wallet_mode"
down_revision = "0026_ai_point_plans"
branch_labels = None
depends_on = None


def upgrade():
    for table in ("tenant_billing_policies", "billing_reservations"):
        op.add_column(
            table,
            sa.Column(
                "overage_wallet_mode",
                sa.String(12),
                nullable=False,
                server_default="sandbox",
            ),
        )


def downgrade():
    for table in ("tenant_billing_policies", "billing_reservations"):
        if op.get_bind().scalar(
            sa.text(f"SELECT 1 FROM {table} WHERE overage_wallet_mode='live' LIMIT 1")
        ):
            raise RuntimeError("Live wallet records require their authorization mode")
    for table in ("tenant_billing_policies", "billing_reservations"):
        op.drop_column(table, "overage_wallet_mode")
