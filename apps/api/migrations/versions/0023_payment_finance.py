"""Invoice requests and reviewable payment settlement differences."""

import sqlalchemy as sa
from alembic import op

revision = "0023_payment_finance"
down_revision = "0022_commercial_scope"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "billing_invoice_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "order_id",
            sa.Uuid(),
            sa.ForeignKey("billing_payment_orders.id", ondelete="RESTRICT"),
            nullable=False,
            unique=True,
        ),
        sa.Column("actor_user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("title", sa.String(160), nullable=False),
        sa.Column("tax_id", sa.String(64)),
        sa.Column("amount_minor", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint("amount_minor > 0", name="ck_invoice_request_positive"),
    )
    op.create_table(
        "billing_payment_differences",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "run_id",
            sa.Uuid(),
            sa.ForeignKey("billing_reconciliation_runs.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("reference_id", sa.String(160), nullable=False),
        sa.Column("evidence", sa.JSON(), nullable=False),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.Column(
            "reviewed_by_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="SET NULL"),
        ),
        sa.Column("review_note", sa.String(500)),
    )
    op.create_index(
        "ix_billing_payment_differences_run_id", "billing_payment_differences", ["run_id"]
    )


def downgrade():
    op.drop_table("billing_payment_differences")
    op.drop_table("billing_invoice_requests")
