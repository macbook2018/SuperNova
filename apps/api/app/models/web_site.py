from uuid import UUID

from sqlalchemy import JSON, BigInteger, ForeignKey, ForeignKeyConstraint, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class WebSite(Base):
    __tablename__ = "web_sites"
    __table_args__ = (
        ForeignKeyConstraint(
            ["tenant_id", "persona_id"],
            ["personas.tenant_id", "personas.id"],
            ondelete="RESTRICT",
        ),
    )

    id: Mapped[UUID] = mapped_column(Uuid, primary_key=True)
    tenant_id: Mapped[UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="CASCADE"), index=True
    )
    persona_id: Mapped[UUID] = mapped_column(Uuid)
    name: Mapped[str] = mapped_column(String(80))
    origins: Mapped[list[str]] = mapped_column(JSON)
    source_secret: Mapped[str] = mapped_column(Text)
    gateway_secret: Mapped[str] = mapped_column(Text)


class WebVisitorMigration(Base):
    __tablename__ = "web_visitor_migrations"

    site_id: Mapped[UUID] = mapped_column(
        ForeignKey("web_sites.id", ondelete="CASCADE"), primary_key=True
    )
    identity_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    resume_until: Mapped[int] = mapped_column(BigInteger)
