"""Tenant-owned channel bindings and routing policies."""

import sqlalchemy as sa
from alembic import op

revision = "0021_channel_accounts"
down_revision = "0020_persona_followup"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint("uq_api_keys_tenant_id", "api_keys", ["tenant_id", "id"])
    op.create_table(
        "channel_accounts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("source_account_id", sa.Uuid(), nullable=False),
        sa.Column("platform", sa.String(16), nullable=False),
        sa.Column("account_wxid", sa.String(255), nullable=False),
        sa.Column("mode", sa.String(16), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("persona_id", sa.Uuid(), nullable=False),
        sa.Column("api_key_id", sa.Uuid(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("private_enabled", sa.Boolean(), nullable=False),
        sa.Column("prevent_self_reply", sa.Boolean(), nullable=False),
        sa.Column("group_rules", sa.JSON(), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True)),
        sa.Column("last_activity_at", sa.DateTime(timezone=True)),
        sa.Column("last_error_at", sa.DateTime(timezone=True)),
        sa.Column("last_success_at", sa.DateTime(timezone=True)),
        sa.Column("last_error_code", sa.String(64)),
        sa.Column("received_count", sa.BigInteger(), nullable=False),
        sa.Column("sent_count", sa.BigInteger(), nullable=False),
        sa.Column("failed_count", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.UniqueConstraint("tenant_id", "id", name="uq_channel_tenant_id"),
        sa.UniqueConstraint("tenant_id", "platform", "account_wxid", name="uq_channel_binding"),
        sa.UniqueConstraint("source_account_id", name="uq_channel_source_account"),
        sa.UniqueConstraint("api_key_id", name="uq_channel_api_key"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "persona_id"],
            ["personas.tenant_id", "personas.id"],
            name="fk_channel_persona",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "api_key_id"],
            ["api_keys.tenant_id", "api_keys.id"],
            name="fk_channel_api_key",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "(platform = 'wechat' AND mode IN ('wextool', 'astrbot')) OR "
            "(platform = 'wecom_kf' AND mode = 'official')",
            name="ck_channel_platform_mode",
        ),
    )


def downgrade() -> None:
    op.drop_table("channel_accounts")
    op.drop_constraint("uq_api_keys_tenant_id", "api_keys", type_="unique")
