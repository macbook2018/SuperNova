from collections.abc import Iterator
from dataclasses import dataclass
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import CurrentPrincipal, DatabaseSession
from app.api.knowledge_versions import authorize_index_owner
from app.knowledge.chunk_drafts import apply_change, candidate, draft_state, open_draft
from app.knowledge.indexing import (
    IndexConflict,
    create_index_build,
    lock_index_kb,
    switch_index_release,
)
from app.knowledge.preview import preview_chunk, published_chunk_page
from app.models.catalog import KnowledgeBase
from app.models.chunk_drafts import ChunkDraft, ChunkDraftChange, DraftChunk
from app.models.knowledge import KnowledgeDocument, KnowledgeIndexRelease
from app.schemas.chunk_drafts import (
    ArchivedDraft,
    BaseSnapshot,
    DraftChangeRequest,
    DraftHistoryEntry,
    DraftPage,
    DraftState,
    DraftVersion,
)
from app.schemas.knowledge import DocumentChunkPage, IndexStateRead

router = APIRouter(
    prefix="/knowledge-bases/{knowledge_base_id}/documents/{document_id}/chunk-drafts",
    tags=["知识库切片草稿"],
)


@dataclass
class DocumentScope:
    db: Session
    kb: KnowledgeBase
    live: DocumentChunkPage
    actor: UUID


def authorized_document(
    knowledge_base_id: UUID,
    document_id: UUID,
    principal: CurrentPrincipal,
    db: DatabaseSession,
) -> Iterator[DocumentScope]:
    tenant = principal.tenant.id
    authorize_index_owner(db, principal, knowledge_base_id)
    try:
        kb = lock_index_kb(db, tenant, knowledge_base_id)
        # Legacy workers may update the document without acquiring the KB lock.
        db.execute(
            select(KnowledgeDocument.id)
            .where(
                KnowledgeDocument.tenant_id == tenant,
                KnowledgeDocument.knowledge_base_id == kb.id,
                KnowledgeDocument.id == document_id,
            )
            .with_for_update()
        )
        live = published_chunk_page(db, tenant, kb.id, document_id, 1, 0, None)
        yield DocumentScope(db, kb, live, principal.user.id)
    except IndexConflict as err:
        raise HTTPException(
            409,
            detail={
                "code": str(err),
                "message": "草稿修订、在线索引或构建状态已变化，请重新读取后再操作",
            },
        ) from None
    except LookupError:
        raise HTTPException(
            404, detail={"code": "draft_not_found", "message": "文档、草稿或切片不存在"}
        ) from None
    except ValueError as err:
        messages = {
            "draft_unchanged": "正文没有变化",
            "draft_split_invalid": "请在正文中间选择拆分位置，每份文档最多 5000 片",
            "draft_chunks_not_adjacent": "只能合并本草稿中前后相邻的两片",
            "draft_text_invalid": "切片正文须有可见内容，最多 8000 个字符",
        }
        if str(err) in messages:
            raise HTTPException(
                422, detail={"code": str(err), "message": messages[str(err)]}
            ) from None
        raise HTTPException(
            409,
            detail={
                "code": "index_embedding_unavailable",
                "message": "索引所用的向量模型配置不可用或已变化",
            },
        ) from None


Scope = Annotated[DocumentScope, Depends(authorized_document)]


def _draft(scope, draft_id):
    draft = scope.db.scalar(
        select(ChunkDraft).where(
            ChunkDraft.tenant_id == scope.kb.tenant_id,
            ChunkDraft.knowledge_base_id == scope.kb.id,
            ChunkDraft.document_id == scope.live.document_id,
            ChunkDraft.id == draft_id,
        )
    )
    if draft is None:
        raise LookupError("draft_not_found")
    return draft


def _commit_draft(db, draft):
    state = draft_state(draft, candidate(db, draft))
    db.commit()
    return state


def _check_revision(draft, payload):
    if draft.base_snapshot != payload.snapshot or draft.revision != payload.revision:
        raise IndexConflict("draft_revision_changed")


def _current(scope, draft_id, payload):
    draft = _draft(scope, draft_id)
    _check_revision(draft, payload)
    if draft.base_snapshot != scope.live.snapshot:
        raise IndexConflict("draft_base_changed")
    return draft


@router.get("", response_model=list[ArchivedDraft])
def list_document_drafts(
    scope: Scope,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=30)] = 10,
):
    drafts = scope.db.execute(
        select(ChunkDraft, KnowledgeIndexRelease)
        .outerjoin(
            KnowledgeIndexRelease,
            (KnowledgeIndexRelease.id == ChunkDraft.candidate_id)
            & (KnowledgeIndexRelease.tenant_id == scope.kb.tenant_id)
            & (KnowledgeIndexRelease.knowledge_base_id == scope.kb.id),
        )
        .where(
            ChunkDraft.tenant_id == scope.kb.tenant_id,
            ChunkDraft.knowledge_base_id == scope.kb.id,
            ChunkDraft.document_id == scope.live.document_id,
            ChunkDraft.revision > 0,
        )
        .order_by(ChunkDraft.created_at.desc(), ChunkDraft.id.desc())
        .offset(offset)
        .limit(limit)
    )
    return [
        ArchivedDraft(
            **draft_state(d, release).model_dump(),
            created_at=d.created_at,
            published_by=d.published_by,
        )
        for d, release in drafts
    ]


@router.post("", response_model=DraftState)
def start_chunk_draft(scope: Scope, payload: BaseSnapshot):
    if payload.snapshot != scope.live.snapshot:
        raise IndexConflict("draft_base_changed")
    draft = open_draft(scope.db, scope.kb, scope.live, scope.actor)
    return _commit_draft(scope.db, draft)


@router.get("/{draft_id}", response_model=DraftPage)
def get_chunk_draft(
    scope: Scope,
    draft_id: UUID,
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=50)] = 10,
    revision: Annotated[int | None, Query(ge=0)] = None,
):
    draft = _draft(scope, draft_id)
    if revision is not None and draft.revision != revision:
        raise IndexConflict("draft_revision_changed")
    rows = scope.db.scalars(
        select(DraftChunk)
        .where(DraftChunk.draft_id == draft.id)
        .order_by(DraftChunk.position)
        .offset(offset)
        .limit(limit)
    )
    return DraftPage(
        **draft_state(draft, candidate(scope.db, draft)).model_dump(),
        items=[preview_chunk(r.id, r.position, r.content, r.metadata_json) for r in rows],
    )


@router.get("/{draft_id}/changes", response_model=list[DraftHistoryEntry])
def list_chunk_changes(
    scope: Scope,
    draft_id: UUID,
    before: Annotated[int | None, Query(gt=0)] = None,
    limit: Annotated[int, Query(ge=1, le=30)] = 10,
):
    draft = _draft(scope, draft_id)
    query = select(ChunkDraftChange).where(ChunkDraftChange.draft_id == draft.id)
    if before is not None:
        query = query.where(ChunkDraftChange.revision < before)
    return scope.db.scalars(query.order_by(ChunkDraftChange.revision.desc()).limit(limit)).all()


@router.post("/{draft_id}/changes", response_model=DraftState)
def change_draft_chunk(scope: Scope, draft_id: UUID, payload: DraftChangeRequest):
    draft = _current(scope, draft_id, payload)
    apply_change(scope.db, draft, payload.change, scope.actor)
    return _commit_draft(scope.db, draft)


@router.post("/{draft_id}/prepare", response_model=DraftState, status_code=202)
def prepare_chunk_draft(scope: Scope, draft_id: UUID, payload: DraftVersion):
    draft = _current(scope, draft_id, payload)
    if draft.revision == 0:
        raise IndexConflict("draft_has_no_changes")
    existing = candidate(scope.db, draft)
    if existing is None or existing.status in {"failed", "retired"}:
        release = create_index_build(
            scope.db,
            tenant_id=scope.kb.tenant_id,
            knowledge_base_id=scope.kb.id,
            expected_generation=draft.base_generation,
            request_key=f"draft-{uuid4()}",
            config={},
            draft=draft,
        )
        draft.candidate_id = release.id
        scope.db.flush()
    return _commit_draft(scope.db, draft)


@router.post("/{draft_id}/publish", response_model=IndexStateRead)
def publish_chunk_draft(scope: Scope, draft_id: UUID, payload: DraftVersion):
    draft = _draft(scope, draft_id)
    _check_revision(draft, payload)
    if not draft.candidate_id:
        raise IndexConflict("draft_candidate_required")
    if scope.live.active_release_id == draft.candidate_id:
        return IndexStateRead(
            generation=scope.live.generation, active_release_id=draft.candidate_id
        )
    if scope.live.snapshot != draft.base_snapshot:
        raise IndexConflict("draft_base_changed")
    state = switch_index_release(
        scope.db,
        tenant_id=scope.kb.tenant_id,
        knowledge_base_id=scope.kb.id,
        release_id=draft.candidate_id,
        expected_generation=draft.base_generation,
        edit_draft_id=draft.id,
    )
    draft.published_by = scope.actor
    scope.db.commit()
    return IndexStateRead(generation=state.generation, active_release_id=state.active_release_id)


@router.post("/{draft_id}/restore", response_model=IndexStateRead)
def restore_before_chunk_edit(scope: Scope, draft_id: UUID, payload: BaseSnapshot):
    draft = _draft(scope, draft_id)
    if (
        scope.live.edited_draft_id != draft.id
        or scope.live.snapshot != payload.snapshot
        or scope.live.active_release_id != draft.candidate_id
    ):
        raise IndexConflict("draft_base_changed")
    state = switch_index_release(
        scope.db,
        tenant_id=scope.kb.tenant_id,
        knowledge_base_id=scope.kb.id,
        release_id=draft.base_release_id,
        expected_generation=scope.live.generation,
        rollback=True,
    )
    scope.db.commit()
    return IndexStateRead(generation=state.generation, active_release_id=state.active_release_id)
