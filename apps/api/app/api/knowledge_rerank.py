from datetime import datetime
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from app.api.deps import CurrentPrincipal, DatabaseSession
from app.knowledge import rerank
from app.models.catalog import KnowledgeBase, Persona, PersonaKnowledgeBase
from app.models.rerank import PersonaRerankConfig, PersonaRerankGrant, RerankAttempt

router = APIRouter(prefix="/personas/{persona_id}/knowledge-rerank", tags=["人格知识精排"])


class Destination(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    source: Literal["platform", "byok"]
    provider_id: UUID | None = None
    model: str = Field(min_length=1, max_length=120)
    endpoint: str = Field(min_length=1, max_length=2048)
    timeout_ms: int = Field(ge=200, le=5000, default=1800)

    @model_validator(mode="after")
    def check_source(self):
        if (self.source == "byok") != (self.provider_id is not None):
            raise ValueError("自带凭据时必须选择本工作空间的供应商")
        return self


class Policy(Destination):
    knowledge_base_ids: list[UUID] = Field(min_length=1, max_length=100)


class SavedPolicy(Destination):
    knowledge_base_ids: list[UUID]


class AttemptRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    operation: str
    model: str
    status: str
    candidate_count: int
    latency_ms: int | None
    input_tokens: int | None
    output_tokens: int | None
    created_at: datetime


class PlatformOption(BaseModel):
    endpoint: str
    model: str


class RerankState(BaseModel):
    config: SavedPolicy | None
    platform: PlatformOption | None
    latest_attempt: AttemptRead | None


def _owner(db, principal, persona_id, *, lock=False):
    if principal.membership.role != "owner":
        raise HTTPException(
            403, detail={"code": "owner_required", "message": "需要工作空间所有者权限"}
        )
    query = select(Persona.id).where(
        Persona.tenant_id == principal.tenant.id, Persona.id == persona_id
    )
    if db.scalar(query.with_for_update() if lock else query) is None:
        raise HTTPException(404, detail={"code": "persona_not_found", "message": "人格不存在"})
    return principal.tenant.id


def _route(db, tenant_id, payload):
    try:
        return rerank.resolve_route(db, tenant_id, payload)
    except ValueError:
        raise HTTPException(
            409,
            detail={
                "code": "rerank_provider_unavailable",
                "message": "精排供应商不可用，请核对已允许的地址、模型和凭据",
            },
        ) from None


@router.get("", response_model=RerankState)
def get_state(persona_id: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    tenant_id = _owner(db, principal, persona_id)
    config = db.get(PersonaRerankConfig, (tenant_id, persona_id), populate_existing=True)
    saved = None
    if config:
        saved = SavedPolicy(
            **{k: getattr(config, k) for k in Destination.model_fields},
            knowledge_base_ids=sorted(rerank.grant_ids(db, tenant_id, persona_id)),
        )
    last = db.scalar(
        select(RerankAttempt)
        .where(
            RerankAttempt.tenant_id == tenant_id,
            RerankAttempt.persona_id == persona_id,
        )
        .order_by(RerankAttempt.created_at.desc(), RerankAttempt.id.desc())
        .limit(1)
    )
    return RerankState(config=saved, platform=rerank.platform_option(), latest_attempt=last)


@router.put("", response_model=RerankState)
def save_policy(
    persona_id: UUID, payload: Policy, principal: CurrentPrincipal, db: DatabaseSession
):
    tenant_id = _owner(db, principal, persona_id, lock=True)
    route = _route(db, tenant_id, payload)
    ids = set(payload.knowledge_base_ids)
    bound = set(
        db.scalars(
            select(PersonaKnowledgeBase.knowledge_base_id)
            .join(
                KnowledgeBase,
                KnowledgeBase.id == PersonaKnowledgeBase.knowledge_base_id,
            )
            .where(
                PersonaKnowledgeBase.tenant_id == tenant_id,
                PersonaKnowledgeBase.persona_id == persona_id,
                PersonaKnowledgeBase.knowledge_base_id.in_(ids),
                KnowledgeBase.tenant_id == tenant_id,
                KnowledgeBase.enabled.is_(True),
            )
            .with_for_update(read=True)
        )
    )
    if ids != bound:
        raise HTTPException(
            409,
            detail={
                "code": "rerank_scope_invalid",
                "message": "只能授权已保存并绑定到当前人格的启用知识库",
            },
        )
    row = db.get(PersonaRerankConfig, (tenant_id, persona_id))
    if row is None:
        row = PersonaRerankConfig(tenant_id=tenant_id, persona_id=persona_id)
        db.add(row)
    for name in Destination.model_fields:
        setattr(row, name, getattr(payload, name))
    row.credential_ref = route.credential_ref
    row.revision = uuid4()
    try:
        db.flush()
        db.execute(
            delete(PersonaRerankGrant).where(
                PersonaRerankGrant.tenant_id == tenant_id,
                PersonaRerankGrant.persona_id == persona_id,
            )
        )
        db.add_all(
            PersonaRerankGrant(tenant_id=tenant_id, persona_id=persona_id, knowledge_base_id=i)
            for i in ids
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            409,
            detail={
                "code": "rerank_scope_changed",
                "message": "知识库或供应商已变更，请刷新后重试",
            },
        ) from None
    return get_state(persona_id, principal, db)


@router.delete("", response_model=RerankState)
def disable_policy(persona_id: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    tenant_id = _owner(db, principal, persona_id, lock=True)
    db.execute(
        delete(PersonaRerankConfig).where(
            PersonaRerankConfig.tenant_id == tenant_id,
            PersonaRerankConfig.persona_id == persona_id,
        )
    )
    db.commit()
    return get_state(persona_id, principal, db)


class ProbeResult(BaseModel):
    status: str
    latency_ms: int
    matched_expected: bool | None


@router.post("/probe", response_model=ProbeResult)
def probe(persona_id: UUID, payload: Destination, principal: CurrentPrincipal, db: DatabaseSession):
    tenant_id = _owner(db, principal, persona_id, lock=True)
    route = _route(db, tenant_id, payload)
    attempt = rerank.start_attempt(
        db, tenant_id, persona_id, route, "probe", len(rerank.PROBE_DOCUMENTS)
    )
    db.commit()
    outcome, elapsed = rerank.finish_attempt(
        db,
        attempt,
        route,
        rerank.PROBE_QUERY,
        rerank.PROBE_DOCUMENTS,
    )
    return ProbeResult(
        status=outcome.status,
        latency_ms=elapsed,
        matched_expected=outcome.scores[1] > outcome.scores[0] if outcome.scores else None,
    )
