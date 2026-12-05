from uuid import UUID

from fastapi import APIRouter, HTTPException
from sqlalchemy import delete, select

from app.api.deps import CurrentPrincipal, DatabaseSession
from app.api.knowledge_versions import authorize_index_owner
from app.knowledge.chinese_terms import ALGORITHM, SYNONYMS, TOKENIZER
from app.knowledge.indexing import lock_index_kb
from app.knowledge.lexical_index import coverage
from app.models.catalog import KnowledgeBase
from app.models.lexical import KnowledgeLexicalConfig as Config
from app.models.lexical import KnowledgeLexicalPart as Part
from app.schemas.lexical import LexicalIndexRead, LexicalModeUpdate

router = APIRouter(
    prefix="/knowledge-bases/{knowledge_base_id}/lexical-index", tags=["知识库中文检索"]
)


def _read(db, tenant, kb):
    config = db.get(Config, (tenant, kb))
    if config is None:
        return LexicalIndexRead(algorithm="pg_trgm", effective_algorithm="pg_trgm", status="off")
    counts = coverage(db, tenant, kb)
    if counts["failed_documents"]:
        status = "failed"
    elif not counts["total_chunks"]:
        status = "empty"
    elif counts["ready_documents"] == counts["documents"]:
        status = "ready"
    else:
        status = "building"
    return LexicalIndexRead(
        algorithm=ALGORITHM,
        effective_algorithm=ALGORITHM if status == "ready" else "pg_trgm",
        status=status,
        **counts,
        tokenizer_version=TOKENIZER,
        synonym_version=SYNONYMS,
    )


@router.get("", response_model=LexicalIndexRead)
def read_lexical_index(knowledge_base_id: UUID, principal: CurrentPrincipal, db: DatabaseSession):
    tenant = principal.tenant.id
    if (
        db.scalar(
            select(KnowledgeBase.id).where(
                KnowledgeBase.tenant_id == tenant,
                KnowledgeBase.id == knowledge_base_id,
                KnowledgeBase.enabled.is_(True),
            )
        )
        is None
    ):
        raise HTTPException(
            404, detail={"code": "knowledge_base_not_found", "message": "知识库不存在"}
        )
    return _read(db, tenant, knowledge_base_id)


@router.put("", response_model=LexicalIndexRead)
def set_lexical_index(
    knowledge_base_id: UUID,
    payload: LexicalModeUpdate,
    principal: CurrentPrincipal,
    db: DatabaseSession,
):
    authorize_index_owner(db, principal, knowledge_base_id)
    tenant = principal.tenant.id
    try:
        kb = lock_index_kb(db, tenant, knowledge_base_id)
    except LookupError as exc:
        raise HTTPException(
            404, detail={"code": "knowledge_base_not_found", "message": "知识库不存在"}
        ) from exc
    if not kb.enabled:
        raise HTTPException(
            409, detail={"code": "knowledge_base_disabled", "message": "知识库已停用"}
        )
    config = db.get(Config, (tenant, kb.id), populate_existing=True)
    if payload.algorithm == ALGORITHM:
        if config is None:
            db.add(Config(tenant_id=tenant, knowledge_base_id=kb.id, algorithm=ALGORITHM))
        else:
            # Retrying a failed build only discards incomplete derived data.
            db.execute(
                delete(Part).where(
                    Part.tenant_id == tenant,
                    Part.knowledge_base_id == kb.id,
                    Part.status == "failed",
                )
            )
    elif config is not None:
        db.delete(config)
    db.flush()
    result = _read(db, tenant, kb.id)
    db.commit()
    return result
