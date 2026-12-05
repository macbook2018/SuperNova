"""Durable encrypted WeCom customer service sync and delivery queues."""

import sqlalchemy as sa
from alembic import op

revision = "0023_wecom_kf"
down_revision = "0022_channel_gateway"
branch_labels = None
depends_on = None


def upgrade():
    timestamp = sa.DateTime(timezone=True)
    binding_fk = "wecom_kf_bindings.channel_id"
    op.create_table(
        "wecom_kf_bindings",
        sa.Column(
            "channel_id",
            sa.Uuid,
            sa.ForeignKey("channel_accounts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("corp_id", sa.String(128), nullable=False),
        sa.Column("app_scope", sa.String(64), nullable=False),
        sa.Column("credentials", sa.Text, nullable=False),
        sa.Column("owner_scope", sa.String(64), unique=True),
        sa.Column("verified_at", timestamp),
        sa.Column("cursor", sa.String(128)),
    )
    op.create_table(
        "wecom_kf_wakes",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column(
            "channel_id", sa.Uuid, sa.ForeignKey(binding_fk, ondelete="CASCADE"), nullable=False
        ),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("token_ciphertext", sa.Text, nullable=False),
        sa.Column("notified_at", timestamp, nullable=False),
        sa.Column("due_at", timestamp, nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.UniqueConstraint("channel_id", "token_hash", name="uq_wecom_wake_token"),
    )
    op.create_index("ix_wecom_wake_due", "wecom_kf_wakes", ["due_at"])
    op.create_table(
        "wecom_kf_messages",
        sa.Column("id", sa.Uuid, primary_key=True),
        sa.Column(
            "channel_id", sa.Uuid, sa.ForeignKey(binding_fk, ondelete="CASCADE"), nullable=False
        ),
        sa.Column("msgid", sa.String(256), nullable=False),
        sa.Column("payload", sa.Text),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("attempts", sa.Integer, nullable=False),
        sa.Column("activation_at", timestamp, nullable=False),
        sa.Column("sent_at_source", timestamp, nullable=False),
        sa.Column("due_at", timestamp, nullable=False),
        sa.UniqueConstraint("channel_id", "msgid", name="uq_wecom_account_message"),
    )
    op.create_index("ix_wecom_message_due", "wecom_kf_messages", ["state", "due_at"])


def downgrade():
    op.drop_table("wecom_kf_messages")
    op.drop_table("wecom_kf_wakes")
    op.drop_table("wecom_kf_bindings")
