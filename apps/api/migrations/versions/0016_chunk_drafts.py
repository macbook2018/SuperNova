"""Store document editing drafts, ordered chunks and revision history."""

import sqlalchemy as sa
from alembic import op
from app.db.chunk_draft_cleanup_0016 import CREATE_CLEANUP, DROP_CLEANUP

revision = "0016_chunk_drafts"
down_revision = "0015_rag_index_releases"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "knowledge_chunk_drafts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("knowledge_base_id", sa.Uuid(), nullable=False),
        sa.Column("document_id", sa.Uuid(), nullable=False),
        sa.Column("base_snapshot", sa.String(180), nullable=False),
        sa.Column("base_release_id", sa.Uuid()),
        sa.Column("base_generation", sa.BigInteger(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("item_count", sa.Integer(), nullable=False),
        sa.Column(
            "candidate_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_index_releases.id", ondelete="SET NULL"),
        ),
        sa.Column("published_by", sa.Uuid()),
        sa.Column("created_by", sa.Uuid(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id", "document_id"],
            [
                "knowledge_documents.tenant_id",
                "knowledge_documents.knowledge_base_id",
                "knowledge_documents.id",
            ],
            ondelete="CASCADE",
        ),
        sa.UniqueConstraint("document_id", "base_snapshot", name="uq_chunk_draft_snapshot"),
        sa.CheckConstraint("revision >= 0 AND item_count > 0", name="ck_chunk_draft_counts"),
    )
    op.create_table(
        "knowledge_draft_chunks",
        sa.Column(
            "draft_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_chunk_drafts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("source_id", sa.Uuid()),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=False),
    )
    op.create_index("ix_draft_chunk_position", "knowledge_draft_chunks", ["draft_id", "position"])
    op.create_table(
        "knowledge_chunk_draft_changes",
        sa.Column(
            "draft_id",
            sa.Uuid(),
            sa.ForeignKey("knowledge_chunk_drafts.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("revision", sa.Integer(), primary_key=True),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("operation", sa.String(16), nullable=False),
        sa.Column("before", sa.JSON(), nullable=False),
        sa.Column("after", sa.JSON(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
    )

    for statement in CREATE_CLEANUP:
        op.execute(statement)


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS (SELECT 1 FROM knowledge_chunk_drafts)")):
        raise RuntimeError("Cannot drop retained knowledge chunk drafts and editing history")
    for statement in DROP_CLEANUP:
        op.execute(statement)
    op.drop_table("knowledge_chunk_draft_changes")
    op.drop_table("knowledge_draft_chunks")
    op.drop_table("knowledge_chunk_drafts")
