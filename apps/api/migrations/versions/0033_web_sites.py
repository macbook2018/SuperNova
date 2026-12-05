"""Website settings and private adapter credentials after inbox v1."""

import sqlalchemy as sa
from alembic import op

revision = "0033_web_sites"
down_revision = "0032_customer_inbox"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "web_sites",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("persona_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(80), nullable=False),
        sa.Column("origins", sa.JSON(), nullable=False),
        sa.Column("source_secret", sa.Text(), nullable=False),
        sa.Column("gateway_secret", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id", "persona_id"], ["personas.tenant_id", "personas.id"], ondelete="RESTRICT"
        ),
    )
    op.create_index("ix_web_sites_tenant_id", "web_sites", ["tenant_id"])


def downgrade():
    op.drop_table("web_sites")
