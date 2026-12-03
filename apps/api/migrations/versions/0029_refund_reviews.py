"""Persist refund applications, review decisions and channel recovery."""

import sqlalchemy as sa
from alembic import op

revision = "0029_refund_reviews"
down_revision = "0028_parallel_pending_orders"
branch_labels = None
depends_on = None

TABLE = "billing_payment_refunds"
CHECK = "ck_payment_refund_state"


def upgrade():
    op.drop_constraint(CHECK, TABLE, type_="check")
    op.create_check_constraint(
        CHECK, TABLE, "state IN ('requested','rejected','pending','failed','refunded')"
    )
    op.add_column(
        TABLE, sa.Column("origin", sa.String(12), nullable=False, server_default="customer")
    )
    op.add_column(TABLE, sa.Column("reason", sa.String(300)))
    op.add_column(TABLE, sa.Column("review_note", sa.String(300)))
    op.add_column(TABLE, sa.Column("reviewed_by_user_id", sa.Uuid(), sa.ForeignKey("users.id")))
    for name in ("reviewed_at", "accepted_at", "next_check_at"):
        op.add_column(TABLE, sa.Column(name, sa.DateTime(timezone=True)))
    op.add_column(TABLE, sa.Column("channel_message", sa.String(300)))
    op.create_index("ix_payment_refunds_next_check", TABLE, ["state", "next_check_at"])


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT 1 FROM billing_payment_refunds WHERE state IN ('requested','rejected') "
            "OR reviewed_at IS NOT NULL OR reason IS NOT NULL LIMIT 1"
        )
    ):
        raise RuntimeError("Refund applications and review history require the current schema")
    op.drop_index("ix_payment_refunds_next_check", table_name=TABLE)
    for name in (
        "origin",
        "reason",
        "review_note",
        "reviewed_by_user_id",
        "reviewed_at",
        "accepted_at",
        "next_check_at",
        "channel_message",
    ):
        op.drop_column(TABLE, name)
    op.drop_constraint(CHECK, TABLE, type_="check")
    op.create_check_constraint(CHECK, TABLE, "state IN ('pending','failed','refunded')")
