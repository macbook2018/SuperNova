"""Opt-in, rebuildable Chinese lexical index. Existing knowledge bases start on pg_trgm."""

import sqlalchemy as sa
from alembic import op
from app.db.lexical_guards_0017 import CREATE_GUARDS, DROP_GUARDS

revision = "0017_chinese_bm25"
down_revision = "0016_chunk_drafts"
branch_labels = None
depends_on = None


def _key(name):
    return sa.Column(name, sa.Uuid(), primary_key=True)


def _scope_fk(table, columns, targets):
    return sa.ForeignKeyConstraint(
        columns, [f"{table}.{col}" for col in targets], ondelete="CASCADE"
    )


def upgrade() -> None:
    kb = ["tenant_id", "knowledge_base_id"]
    doc = [*kb, "document_id"]
    op.create_table(
        "knowledge_lexical_configs",
        *(_key(k) for k in kb),
        sa.Column("algorithm", sa.String(32), nullable=False),
        sa.Column("last_batch_at", sa.DateTime(timezone=True)),
        _scope_fk("knowledge_bases", kb, ["tenant_id", "id"]),
    )
    op.create_table(
        "knowledge_lexical_parts",
        *(_key(k) for k in doc),
        sa.Column("release_id", sa.Uuid()),
        sa.Column("source_sha256", sa.String(64)),
        sa.Column("source_version", sa.Integer(), nullable=False),
        sa.Column("expected_chunks", sa.Integer(), nullable=False),
        sa.Column("indexed_chunks", sa.Integer(), nullable=False),
        sa.Column("total_length", sa.BigInteger(), nullable=False),
        sa.Column("last_index", sa.Integer(), nullable=False),
        sa.Column("status", sa.String(12), nullable=False),
        sa.CheckConstraint(
            "status IN ('building','ready','failed')", name="ck_lexical_part_status"
        ),
        _scope_fk("knowledge_lexical_configs", kb, kb),
        _scope_fk("knowledge_documents", doc, [*kb, "id"]),
    )
    for table, extra in (
        ("knowledge_lexical_terms", [sa.Column("chunk_frequency", sa.Integer(), nullable=False)]),
        (
            "knowledge_lexical_postings",
            [
                _key("chunk_id"),
                sa.Column("frequency", sa.Integer(), nullable=False),
                sa.Column("chunk_length", sa.Integer(), nullable=False),
            ],
        ),
    ):
        op.create_table(
            table,
            *(_key(k) for k in kb),
            sa.Column("term", sa.String(96), primary_key=True),
            _key("document_id"),
            *extra,
            _scope_fk("knowledge_lexical_parts", doc, doc),
        )
        op.create_index("ix_" + table.removeprefix("knowledge_") + "_document", table, doc)
    for statement in CREATE_GUARDS:
        op.execute(statement)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM knowledge_lexical_configs)")):
        raise RuntimeError("Disable configured lexical indexes before dropping their configuration")
    for statement in DROP_GUARDS:
        op.execute(statement)
    for table in ("postings", "terms", "parts", "configs"):
        op.drop_table("knowledge_lexical_" + table)
