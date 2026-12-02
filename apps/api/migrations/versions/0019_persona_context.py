"""Per-Persona evidence selection and answer-model context limits."""

import sqlalchemy as sa
from alembic import op

revision = "0019_persona_context"
down_revision = "0018_persona_rerank"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "personas",
        sa.Column(
            "knowledge_context_mode", sa.String(20), nullable=False, server_default="matched_only"
        ),
    )
    op.add_column(
        "personas",
        sa.Column("knowledge_context_tokens", sa.Integer(), nullable=False, server_default="4096"),
    )
    op.add_column(
        "personas",
        sa.Column("model_context_window", sa.Integer(), nullable=False, server_default="8192"),
    )
    op.create_check_constraint(
        "ck_persona_context_mode",
        "personas",
        "knowledge_context_mode IN ('matched_only','section_window')",
    )
    op.create_check_constraint(
        "ck_persona_context_budget", "personas", "knowledge_context_tokens BETWEEN 256 AND 32768"
    )
    op.create_check_constraint(
        "ck_persona_model_window", "personas", "model_context_window BETWEEN 512 AND 2097152"
    )


def downgrade():
    for name in ("ck_persona_model_window", "ck_persona_context_budget", "ck_persona_context_mode"):
        op.drop_constraint(name, "personas", type_="check")
    for col in ("model_context_window", "knowledge_context_tokens", "knowledge_context_mode"):
        op.drop_column("personas", col)
