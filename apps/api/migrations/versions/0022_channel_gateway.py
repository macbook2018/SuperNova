"""Attribute bound channel usage and deduplicate direct WeChat deliveries."""

import sqlalchemy as sa
from alembic import op

revision = "0022_channel_gateway"
down_revision = "0021_channel_accounts"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("usage_records", sa.Column("channel_account_id", sa.Uuid(), nullable=True))
    op.add_column("usage_records", sa.Column("channel_session_id", sa.String(64), nullable=True))
    op.create_foreign_key(
        "fk_usage_channel_account",
        "usage_records",
        "channel_accounts",
        ["channel_account_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("ix_usage_records_channel_account_id", "usage_records", ["channel_account_id"])
    op.create_table(
        "channel_chat_receipts",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "channel_account_id",
            sa.Uuid(),
            sa.ForeignKey("channel_accounts.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("session_id", sa.String(64), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("state", sa.String(16), nullable=False),
        sa.Column("error_code", sa.String(64)),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
    )


def downgrade():
    op.drop_table("channel_chat_receipts")
    op.drop_index("ix_usage_records_channel_account_id", table_name="usage_records")
    op.drop_constraint("fk_usage_channel_account", "usage_records", type_="foreignkey")
    op.drop_column("usage_records", "channel_session_id")
    op.drop_column("usage_records", "channel_account_id")
