from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Uuid,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class PersonaRerankConfig(Base):
    __tablename__ = "persona_rerank_configs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "persona_id"], ["personas.tenant_id", "personas.id"], ondelete="CASCADE"
        ),
        ForeignKeyConstraint(
            ["tenant_id", "provider_id"],
            ["model_providers.tenant_id", "model_providers.id"],
            ondelete="CASCADE",
        ),
        CheckConstraint(
            "(source = 'platform' AND provider_id IS NULL AND credential_ref IS NOT NULL) OR "
            "(source = 'byok' AND provider_id IS NOT NULL AND credential_ref IS NULL)",
            name="ck_rerank_source",
        ),
        CheckConstraint("timeout_ms BETWEEN 200 AND 5000", name="ck_rerank_timeout"),
    )
    tenant_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    persona_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    revision: Mapped[UUID] = mapped_column(Uuid, default=uuid4)
    source: Mapped[str] = mapped_column(String(16))
    provider_id: Mapped[UUID | None] = mapped_column(Uuid)
    credential_ref: Mapped[str | None] = mapped_column(String(120))
    model: Mapped[str] = mapped_column(String(120))
    endpoint: Mapped[str] = mapped_column(String(2048))
    timeout_ms: Mapped[int] = mapped_column(Integer)


class PersonaRerankGrant(Base):
    __tablename__ = "persona_rerank_grants"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "persona_id"],
            ["persona_rerank_configs.tenant_id", "persona_rerank_configs.persona_id"],
            ondelete="CASCADE",
        ),
        ForeignKeyConstraint(
            ["tenant_id", "persona_id", "knowledge_base_id"],
            [
                "persona_knowledge_bases.tenant_id",
                "persona_knowledge_bases.persona_id",
                "persona_knowledge_bases.knowledge_base_id",
            ],
            ondelete="CASCADE",
        ),
    )
    tenant_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    persona_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    knowledge_base_id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)


class RerankAttempt(Base):
    __tablename__ = "knowledge_rerank_attempts"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "persona_id"], ["personas.tenant_id", "personas.id"], ondelete="CASCADE"
        ),
        Index("ix_rerank_attempt_persona", "tenant_id", "persona_id", "created_at"),
    )
    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True, default=uuid4)
    tenant_id: Mapped[UUID] = mapped_column(Uuid)
    persona_id: Mapped[UUID] = mapped_column(Uuid)
    request_id: Mapped[str | None] = mapped_column(String(180))
    operation: Mapped[str] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(120))
    status: Mapped[str] = mapped_column(String(32))
    candidate_count: Mapped[int] = mapped_column(Integer)
    latency_ms: Mapped[int | None] = mapped_column(Integer)
    input_tokens: Mapped[int | None] = mapped_column(BigInteger)
    output_tokens: Mapped[int | None] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
