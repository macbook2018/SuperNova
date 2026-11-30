from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    DDL,
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Uuid,
    event,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.db.lexical_guards_0017 import CREATE_GUARDS, DROP_GUARDS
from app.models.knowledge import KnowledgeChunk, KnowledgeIndexChunk


class KnowledgeLexicalConfig(Base):
    __tablename__ = "knowledge_lexical_configs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id"],
            ["knowledge_bases.tenant_id", "knowledge_bases.id"],
            ondelete="CASCADE",
        ),
    )
    tenant_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    knowledge_base_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    algorithm: Mapped[str] = mapped_column(String(32))
    last_batch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class KnowledgeLexicalPart(Base):
    __tablename__ = "knowledge_lexical_parts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id"],
            ["knowledge_lexical_configs.tenant_id", "knowledge_lexical_configs.knowledge_base_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "knowledge_base_id", "document_id"],
            [
                "knowledge_documents.tenant_id",
                "knowledge_documents.knowledge_base_id",
                "knowledge_documents.id",
            ],
            ondelete="CASCADE",
        ),
        CheckConstraint("status IN ('building','ready','failed')", name="ck_lexical_part_status"),
    )
    tenant_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    knowledge_base_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    document_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    release_id: Mapped[UUID | None] = mapped_column(Uuid)
    source_version: Mapped[int] = mapped_column(Integer)
    source_sha256: Mapped[str | None] = mapped_column(String(64))
    expected_chunks: Mapped[int] = mapped_column(Integer)
    indexed_chunks: Mapped[int] = mapped_column(Integer, default=0)
    total_length: Mapped[int] = mapped_column(BigInteger, default=0)
    last_index: Mapped[int] = mapped_column(Integer, default=-1)
    status: Mapped[str] = mapped_column(String(12))


def _part_fk():
    return ForeignKeyConstraint(
        ["tenant_id", "knowledge_base_id", "document_id"],
        [
            "knowledge_lexical_parts.tenant_id",
            "knowledge_lexical_parts.knowledge_base_id",
            "knowledge_lexical_parts.document_id",
        ],
        ondelete="CASCADE",
    )


class KnowledgeLexicalPosting(Base):
    __tablename__ = "knowledge_lexical_postings"
    __table_args__ = (
        _part_fk(),
        Index("ix_lexical_postings_document", "tenant_id", "knowledge_base_id", "document_id"),
    )
    tenant_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    knowledge_base_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    term: Mapped[str] = mapped_column(String(96), primary_key=True)
    document_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    chunk_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    frequency: Mapped[int] = mapped_column(Integer)
    chunk_length: Mapped[int] = mapped_column(Integer)


class KnowledgeLexicalTerm(Base):
    __tablename__ = "knowledge_lexical_terms"
    __table_args__ = (
        _part_fk(),
        Index("ix_lexical_terms_document", "tenant_id", "knowledge_base_id", "document_id"),
    )
    tenant_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    knowledge_base_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    term: Mapped[str] = mapped_column(String(96), primary_key=True)
    document_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    chunk_frequency: Mapped[int] = mapped_column(Integer)


# Metadata-based test schemas and Alembic installations need the same invalidation.
for table in (KnowledgeChunk.__table__, KnowledgeIndexChunk.__table__):
    KnowledgeLexicalPosting.__table__.add_is_dependent_on(table)
for statement in CREATE_GUARDS:
    event.listen(
        KnowledgeLexicalPosting.__table__,
        "after_create",
        DDL(statement).execute_if(dialect="postgresql"),
    )
for statement in DROP_GUARDS:
    event.listen(
        KnowledgeLexicalPosting.__table__,
        "before_drop",
        DDL(statement).execute_if(dialect="postgresql"),
    )
