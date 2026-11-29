"""Document drafts share the KB lock with index publication and source updates."""

from uuid import uuid4

from sqlalchemy import Uuid, func, insert, literal, select, update

from app.knowledge.indexing import IndexConflict
from app.knowledge.preview import source_locations
from app.models.chunk_drafts import ChunkDraft, ChunkDraftChange, DraftChunk
from app.models.knowledge import KnowledgeChunk, KnowledgeIndexChunk, KnowledgeIndexRelease
from app.schemas.chunk_drafts import DraftState


def source_chunks(tenant_id, kb_id, doc_id, version, release_id):
    if release_id is None:
        model = KnowledgeChunk
        version_filter = model.index_version == version
    else:
        model = KnowledgeIndexChunk
        version_filter = model.release_id == release_id
    return model, (
        model.tenant_id == tenant_id,
        model.knowledge_base_id == kb_id,
        model.document_id == doc_id,
        version_filter,
    )


def open_draft(db, kb, live, actor_id):
    draft = db.scalar(
        select(ChunkDraft).where(
            ChunkDraft.tenant_id == kb.tenant_id,
            ChunkDraft.knowledge_base_id == kb.id,
            ChunkDraft.document_id == live.document_id,
            ChunkDraft.base_snapshot == live.snapshot,
        )
    )
    if draft:
        return draft
    model, scope = source_chunks(
        kb.tenant_id, kb.id, live.document_id, live.document_index_version, live.active_release_id
    )
    count = db.scalar(select(func.count()).select_from(model).where(*scope))
    if not count or count > 5000:
        raise IndexConflict("draft_chunk_count_invalid")
    draft = ChunkDraft(
        id=uuid4(),
        tenant_id=kb.tenant_id,
        knowledge_base_id=kb.id,
        document_id=live.document_id,
        base_snapshot=live.snapshot,
        base_release_id=live.active_release_id,
        base_generation=live.generation,
        created_by=actor_id,
        item_count=count,
        revision=0,
    )
    db.add(draft)
    db.flush()
    # Copy display fields in SQL. Editing and paging never read embedding vectors.
    db.execute(
        insert(DraftChunk.__table__).from_select(
            ["draft_id", "id", "position", "source_id", "content", "metadata_json"],
            select(
                literal(draft.id, type_=Uuid),
                model.id,
                func.row_number().over(order_by=model.chunk_index) - 1,
                model.id,
                model.content,
                model.metadata_json,
            ).where(*scope),
        )
    )
    return draft


def candidate(db, draft):
    if draft.candidate_id is None:
        return None
    return db.scalar(
        select(KnowledgeIndexRelease).where(
            KnowledgeIndexRelease.tenant_id == draft.tenant_id,
            KnowledgeIndexRelease.knowledge_base_id == draft.knowledge_base_id,
            KnowledgeIndexRelease.id == draft.candidate_id,
        )
    )


def draft_state(draft, release):
    status = None if release is None else ("published" if release.published_at else release.status)
    return DraftState(
        id=draft.id,
        snapshot=draft.base_snapshot,
        revision=draft.revision,
        item_count=draft.item_count,
        candidate_status=status,
    )


def _derived_metadata(rows):
    ids, anchors = [], []
    for row in rows:
        meta = row.metadata_json
        for source_id in meta.get("source_chunk_ids") or [str(row.source_id or row.id)]:
            if source_id not in ids:
                ids.append(source_id)
        for loc in source_locations(meta):
            # Offsets in the old chunk no longer describe characters in the edited body.
            anchor = {k: v for k, v in loc.items() if k not in {"chunk_start", "chunk_end"}}
            if anchor and anchor not in anchors:
                anchors.append(anchor)
    result = {"content_origin": "manual", "source_chunk_ids": ids, "original_locations": anchors}
    for key in ("heading_path", "parent_section_id", "parser_version"):
        value = rows[0].metadata_json.get(key)
        if value and all(row.metadata_json.get(key) == value for row in rows):
            result[key] = value
    if result.get("heading_path"):
        result["index_prefix"] = " > ".join(result["heading_path"])
    return result


def apply_change(db, draft, change, actor_id):
    release = candidate(db, draft)
    if release and (release.status == "building" or release.published_at):
        raise IndexConflict("draft_frozen")
    left = db.get(DraftChunk, (draft.id, change.chunk_id))
    if left is None:
        raise LookupError("draft_chunk_not_found")
    parents = [left]
    if change.kind == "edit":
        if change.content == left.content:
            raise ValueError("draft_unchanged")
        contents = [change.content]
    elif change.kind == "split":
        if draft.item_count >= 5000 or change.at >= len(left.content):
            raise ValueError("draft_split_invalid")
        contents = [left.content[: change.at], left.content[change.at :]]
    else:
        right = db.get(DraftChunk, (draft.id, change.next_id))
        if right is None or right.position != left.position + 1:
            raise ValueError("draft_chunks_not_adjacent")
        parents.append(right)
        contents = [left.content + "\n\n" + right.content]
    if any(not body.strip() or len(body) > 8000 or "\x00" in body for body in contents):
        raise ValueError("draft_text_invalid")

    metadata = _derived_metadata(parents)
    replacements = [
        DraftChunk(
            id=uuid4(),
            draft_id=draft.id,
            position=left.position + i,
            content=body,
            source_id=None,
            metadata_json=metadata,
        )
        for i, body in enumerate(contents)
    ]
    delta = len(replacements) - len(parents)
    if delta:
        db.execute(
            update(DraftChunk)
            .where(
                DraftChunk.draft_id == draft.id,
                DraftChunk.position > parents[-1].position,
            )
            .values(position=DraftChunk.position + delta)
        )
    draft.revision += 1
    draft.item_count += delta
    if release:
        release.status = "retired"
        draft.candidate_id = None
    db.add(
        ChunkDraftChange(
            draft_id=draft.id,
            revision=draft.revision,
            actor_id=actor_id,
            operation=change.kind,
            before=[{"id": str(r.id), "content": r.content} for r in parents],
            after=[{"id": str(r.id), "content": r.content} for r in replacements],
        )
    )
    for row in parents:
        db.delete(row)
    db.add_all(replacements)
    db.flush()
