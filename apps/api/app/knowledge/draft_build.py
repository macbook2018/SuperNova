"""Build a candidate from the exact active release and its frozen draft revision."""

import hashlib
from uuid import UUID

from sqlalchemy import select

from app.knowledge.chunk_drafts import source_chunks
from app.models.chunk_drafts import ChunkDraft, DraftChunk
from app.models.knowledge import (
    KnowledgeDocumentIndexRevision,
    KnowledgeIndexMember,
    KnowledgeIndexRelease,
)


def draft_projection(db, release, doc):
    cfg = release.config_json
    base_id = UUID(cfg["base_release_id"]) if cfg["base_release_id"] else None
    model, scope = source_chunks(
        doc.tenant_id, doc.knowledge_base_id, doc.id, doc.active_index_version, base_id
    )
    doc_scope = (doc.tenant_id, doc.knowledge_base_id)
    if base_id:
        base = db.get(KnowledgeIndexRelease, base_id)
        source = db.get(KnowledgeIndexMember, (*doc_scope, base_id, doc.id))
        if (
            not base
            or not source
            or source.status != "ready"
            or source.source_sha256 != doc.sha256
            or source.source_version != doc.active_index_version
        ):
            raise ValueError("index_manifest_changed")
        count = source.chunk_count
        reuse = base.embedding_fingerprint == release.embedding_fingerprint
    else:
        revision = db.get(
            KnowledgeDocumentIndexRevision, (*doc_scope, doc.id, doc.active_index_version)
        )
        count = doc.chunk_count
        reuse = (
            revision is not None
            and revision.profile_origin == "generated"
            and revision.reader_fingerprint == release.embedding_fingerprint
            and revision.source_sha256 == doc.sha256
            and revision.chunk_count == count
        )
    columns = [model.id, model.content, model.metadata_json]
    if reuse:
        columns.append(model.embedding)
    source_rows = db.execute(select(*columns).where(*scope).order_by(model.chunk_index)).all()
    if not source_rows or len(source_rows) != count:
        raise ValueError("index_manifest_changed")
    originals = {r.id: r for r in source_rows}
    if str(doc.id) == cfg["edit_document_id"]:
        draft = db.scalar(
            select(ChunkDraft).where(
                ChunkDraft.id == UUID(cfg["edit_draft_id"]),
                ChunkDraft.tenant_id == doc.tenant_id,
                ChunkDraft.knowledge_base_id == doc.knowledge_base_id,
                ChunkDraft.document_id == doc.id,
                ChunkDraft.candidate_id == release.id,
                ChunkDraft.revision == cfg["edit_revision"],
            )
        )
        if not draft:
            raise ValueError("draft_revision_changed")
        items = db.execute(
            select(DraftChunk.source_id, DraftChunk.content, DraftChunk.metadata_json)
            .where(DraftChunk.draft_id == draft.id)
            .order_by(DraftChunk.position)
        ).all()
        if len(items) != draft.item_count:
            raise ValueError("draft_chunk_count_invalid")
    else:
        items = source_rows
    chunks = []
    for item in items:
        source_id, body, meta = item[0], item.content, item.metadata_json
        original = originals.get(source_id)
        if source_id is not None and (
            original is None or original.content != body or original.metadata_json != meta
        ):
            raise ValueError("index_manifest_changed")
        prefix = meta.get("index_prefix")
        chunks.append(
            {
                "content": body,
                "content_hash": hashlib.sha256(body.encode()).hexdigest(),
                "metadata": meta,
                "index_text": f"{prefix}\n\n{body}" if prefix else body,
                "embedding": original.embedding if reuse and original is not None else None,
            }
        )
    return chunks
