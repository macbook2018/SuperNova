"""Optional, tenant-scoped reranking. Empty settings keep existing retrieval behavior."""

import sqlalchemy as sa
from alembic import op

revision = "0018_persona_rerank"
down_revision = "0017_chinese_bm25"
branch_labels = None
depends_on = None


def scope(primary=False):
    return [
        sa.Column(name, sa.Uuid(), primary_key=primary, nullable=False)
        for name in ("tenant_id", "persona_id")
    ]


def reference(columns, table, targets):
    return sa.ForeignKeyConstraint(columns, [f"{table}.{c}" for c in targets], ondelete="CASCADE")


def upgrade():
    keys = ["tenant_id", "persona_id"]
    op.create_table(
        "persona_rerank_configs",
        *scope(True),
        sa.Column("revision", sa.Uuid(), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("provider_id", sa.Uuid()),
        sa.Column("credential_ref", sa.String(120)),
        sa.Column("model", sa.String(120), nullable=False),
        sa.Column("endpoint", sa.String(2048), nullable=False),
        sa.Column("timeout_ms", sa.Integer(), nullable=False),
        reference(keys, "personas", ["tenant_id", "id"]),
        reference(["tenant_id", "provider_id"], "model_providers", ["tenant_id", "id"]),
        sa.CheckConstraint(
            "(source = 'platform' AND provider_id IS NULL AND credential_ref IS NOT NULL) OR "
            "(source = 'byok' AND provider_id IS NOT NULL AND credential_ref IS NULL)",
            name="ck_rerank_source",
        ),
        sa.CheckConstraint("timeout_ms BETWEEN 200 AND 5000", name="ck_rerank_timeout"),
    )
    binding = [*keys, "knowledge_base_id"]
    op.create_table(
        "persona_rerank_grants",
        *scope(True),
        sa.Column("knowledge_base_id", sa.Uuid(), primary_key=True),
        reference(keys, "persona_rerank_configs", keys),
        reference(binding, "persona_knowledge_bases", binding),
    )
    op.create_table(
        "knowledge_rerank_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        *scope(),
        sa.Column("request_id", sa.String(180)),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("source", sa.String(16), nullable=False),
        sa.Column("model", sa.String(120), nullable=False),
        sa.Column("status", sa.String(32), nullable=False),
        sa.Column("candidate_count", sa.Integer(), nullable=False),
        sa.Column("latency_ms", sa.Integer()),
        sa.Column("input_tokens", sa.BigInteger()),
        sa.Column("output_tokens", sa.BigInteger()),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        reference(keys, "personas", ["tenant_id", "id"]),
    )
    op.create_index("ix_rerank_attempt_persona", "knowledge_rerank_attempts", [*keys, "created_at"])


def downgrade():
    if op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS(SELECT 1 FROM persona_rerank_configs) OR "
            "EXISTS(SELECT 1 FROM knowledge_rerank_attempts)"
        )
    ):
        raise RuntimeError("Archive rerank usage and retire configured policies before downgrading")
    for name in ("knowledge_rerank_attempts", "persona_rerank_grants", "persona_rerank_configs"):
        op.drop_table(name)
