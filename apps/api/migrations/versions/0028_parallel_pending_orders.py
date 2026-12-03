"""Allow independent pending subscription orders in a workspace."""

import sqlalchemy as sa
from alembic import op

revision = "0028_parallel_pending_orders"
down_revision = "0027_live_wallet_mode"
branch_labels = None
depends_on = None

TABLE = "billing_payment_orders"
INDEX = "uq_payment_pending_plan"
PENDING_PLAN = "kind <> 'topup' AND state = 'pending'"


def upgrade():
    op.drop_index(INDEX, table_name=TABLE)


def downgrade():
    if op.get_bind().scalar(sa.text(
        f"SELECT 1 FROM {TABLE} WHERE {PENDING_PLAN} GROUP BY tenant_id HAVING COUNT(*) > 1 LIMIT 1"
    )):
        raise RuntimeError("Multiple pending subscription orders exist in a workspace")
    op.create_index(
        INDEX, TABLE, ["tenant_id"], unique=True,
        postgresql_where=sa.text(PENDING_PLAN), sqlite_where=sa.text(PENDING_PLAN),
    )
