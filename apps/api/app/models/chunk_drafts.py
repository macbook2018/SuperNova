from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    DDL,
    JSON,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    event,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.chunk_draft_cleanup_0016 import CREATE_CLEANUP, DROP_CLEANUP


class ChunkDraft(Base):
    __tablename__ = "knowledge_chunk_drafts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id", "document_id"],
            [
                "knowledge_documents.tenant_id",
                "knowledge_documents.knowledge_base_id",
                "knowledge_documents.id",
            ],
            ondelete="CASCADE",
        ),
        UniqueConstraint("document_id", "base_snapshot", name="uq_chunk_draft_snapshot"),
        CheckConstraint("revision >= 0 AND item_count > 0", name="ck_chunk_draft_counts"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    knowledge_base_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    document_id: Mapped[UUID] = mapped_column(Uuid, nullable=False)
    base_snapshot: Mapped[str] = mapped_column(String(180), nullable=False)
    base_release_id: Mapped[UUID | None] = mapped_column(Uuid)
    base_generation: Mapped[int] = mapped_column(BigInteger)
    revision: Mapped[int] = mapped_column(Integer, default=0)
    item_count: Mapped[int] = mapped_column()
    candidate_id: Mapped[UUID | None] = mapped_column(
        Uuid, ForeignKey("knowledge_index_releases.id", ondelete="SET NULL")
    )
    published_by: Mapped[UUID | None] = mapped_column(Uuid)
    created_by: Mapped[UUID] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class DraftChunk(Base):
    __tablename__ = "knowledge_draft_chunks"
    __table_args__ = (Index("ix_draft_chunk_position", "draft_id", "position"),)
    draft_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("knowledge_chunk_drafts.id", ondelete="CASCADE"), primary_key=True
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    position: Mapped[int] = mapped_column()
    source_id: Mapped[UUID | None] = mapped_column(Uuid)
    content: Mapped[str] = mapped_column(Text)
    metadata_json: Mapped[dict] = mapped_column(JSON)


class ChunkDraftChange(Base):
    __tablename__ = "knowledge_chunk_draft_changes"
    draft_id: Mapped[UUID] = mapped_column(
        Uuid, ForeignKey("knowledge_chunk_drafts.id", ondelete="CASCADE"), primary_key=True
    )
    revision: Mapped[int] = mapped_column(Integer, primary_key=True)
    actor_id: Mapped[UUID] = mapped_column(Uuid)
    operation: Mapped[str] = mapped_column(String(16))
    before: Mapped[list] = mapped_column(JSON)
    after: Mapped[list] = mapped_column(JSON)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


for statement in CREATE_CLEANUP:
    event.listen(
        ChunkDraft.__table__, "after_create", DDL(statement).execute_if(dialect="postgresql")
    )
for statement in DROP_CLEANUP:
    event.listen(
        ChunkDraft.__table__, "before_drop", DDL(statement).execute_if(dialect="postgresql")
    )
