"""Request-local follow-up retrieval settings."""

import sqlalchemy as sa
from alembic import op

revision = "0020_persona_followup"
down_revision = "0019_persona_context"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "personas",
        sa.Column(
            "knowledge_query_mode", sa.String(24), nullable=False, server_default="latest_only"
        ),
    )
    op.add_column(
        "personas",
        sa.Column(
            "knowledge_query_history_tokens", sa.Integer(), nullable=False, server_default="512"
        ),
    )
    op.add_column(
        "personas",
        sa.Column("knowledge_query_timeout_ms", sa.Integer(), nullable=False, server_default="400"),
    )
    op.create_check_constraint(
        "ck_persona_query_mode",
        "personas",
        "knowledge_query_mode IN ('latest_only','followup_local_v1')",
    )
    op.create_check_constraint(
        "ck_persona_query_history", "personas", "knowledge_query_history_tokens BETWEEN 32 AND 2048"
    )
    op.create_check_constraint(
        "ck_persona_query_timeout", "personas", "knowledge_query_timeout_ms BETWEEN 50 AND 1500"
    )


def downgrade():
    for name in ("ck_persona_query_timeout", "ck_persona_query_history", "ck_persona_query_mode"):
        op.drop_constraint(name, "personas", type_="check")
    for column in (
        "knowledge_query_timeout_ms",
        "knowledge_query_history_tokens",
        "knowledge_query_mode",
    ):
        op.drop_column("personas", column)
