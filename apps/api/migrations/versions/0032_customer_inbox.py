"""Store opt-in, tenant-scoped customer conversations and channel delivery state."""

import sqlalchemy as sa
from alembic import op

revision = "0032_customer_inbox"
down_revision = "0031_trial_token_budget"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "inbox_settings",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("enabled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("retention_days", sa.Integer(), nullable=False),
        sa.CheckConstraint("retention_days BETWEEN 1 AND 365"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("tenant_id"),
    )
    op.create_table(
        "inbox_sources",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("platform", sa.String(length=16), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(length=80), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("tenant_id", "platform", "source_id"),
        sa.UniqueConstraint("token_hash"),
    )
    op.create_table(
        "inbox_erased_events",
        sa.Column(
            "tenant_id",
            sa.Uuid(),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("event_hash", sa.String(64), primary_key=True),
    )
    op.create_table(
        "inbox_conversations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("platform", sa.String(length=16), nullable=False),
        sa.Column("source_id", sa.Uuid(), nullable=False),
        sa.Column("source_name", sa.String(length=80), nullable=False),
        sa.Column("external_id", sa.String(length=512), nullable=False),
        sa.Column("kind", sa.String(length=8), nullable=False),
        sa.Column("state", sa.String(length=12), nullable=False),
        sa.Column("assignee_id", sa.Uuid(), nullable=True),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("last_seq", sa.Integer(), nullable=False),
        sa.Column("read_seq", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("kind IN ('private','group')"),
        sa.CheckConstraint("state IN ('open','waiting','human','closed')"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "assignee_id"],
            ["tenant_memberships.tenant_id", "tenant_memberships.user_id"],
        ),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_inbox_tenant_id"),
        sa.UniqueConstraint(
            "tenant_id", "platform", "source_id", "external_id", name="uq_inbox_scope"
        ),
    )
    op.create_index(
        "ix_inbox_updated", "inbox_conversations", ["tenant_id", "updated_at", "id"], unique=False
    )
    op.create_table(
        "inbox_messages",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("conversation_id", sa.Uuid(), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("epoch", sa.Integer(), nullable=False),
        sa.Column("role", sa.String(length=12), nullable=False),
        sa.Column("sender_id", sa.String(length=512), nullable=False),
        sa.Column("sender_name", sa.String(length=256), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column("event_id", sa.String(length=256), nullable=True),
        sa.Column("billing_event_key", sa.String(160), nullable=True),
        sa.Column("reply_to", sa.Uuid(), nullable=True),
        sa.Column("delivery", sa.String(length=24), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint(
            "delivery IN ('received','pending','released','gateway_returned',"
            "'accepted','failed','suppressed')"
        ),
        sa.CheckConstraint("role IN ('customer','assistant','human')"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "conversation_id"],
            ["inbox_conversations.tenant_id", "inbox_conversations.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("conversation_id", "role", "event_id", name="uq_inbox_event"),
        sa.UniqueConstraint("conversation_id", "seq", name="uq_inbox_seq"),
    )
    op.create_index("ix_inbox_expiry", "inbox_messages", ["tenant_id", "created_at"], unique=False)
    op.create_index("ix_inbox_reply_to", "inbox_messages", ["reply_to"], unique=False)
    op.add_column("channel_chat_receipts", sa.Column("inbox_inbound_id", sa.Uuid(), nullable=True))
    op.add_column("wecom_kf_messages", sa.Column("inbox_inbound_id", sa.Uuid(), nullable=True))


def downgrade():
    op.drop_column("channel_chat_receipts", "inbox_inbound_id")
    op.drop_column("wecom_kf_messages", "inbox_inbound_id")
    op.drop_table("inbox_messages")
    op.drop_table("inbox_conversations")
    op.drop_table("inbox_sources")
    op.drop_table("inbox_erased_events")
    op.drop_table("inbox_settings")
