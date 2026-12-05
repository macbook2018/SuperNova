"""Persist the first migration deadline of a legacy web visitor."""

import sqlalchemy as sa
from alembic import op

revision = "0034_web_visitor_migrations"
down_revision = "0033_web_sites"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "web_visitor_migrations",
        sa.Column(
            "site_id",
            sa.Uuid(),
            sa.ForeignKey("web_sites.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("identity_hash", sa.String(64), primary_key=True),
        sa.Column("resume_until", sa.BigInteger(), nullable=False),
    )


def downgrade():
    op.drop_table("web_visitor_migrations")
