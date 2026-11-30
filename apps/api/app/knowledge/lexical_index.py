"""Build bounded batches from active chunks. A partial document is never used for BM25."""

from collections import Counter
from datetime import UTC, datetime

import structlog
from sqlalchemy import and_, case, delete, func, insert, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import DataError

from app.db.session import SessionLocal
from app.knowledge.chinese_terms import ALGORITHM, frequencies
from app.knowledge.chunk_drafts import source_chunks
from app.models.catalog import KnowledgeBase
from app.models.knowledge import (
    KnowledgeDocument,
    KnowledgeIndexMember,
    KnowledgeIndexRelease,
    KnowledgeIndexState,
)
from app.models.lexical import (
    KnowledgeLexicalConfig as Config,
)
from app.models.lexical import (
    KnowledgeLexicalPart as Part,
)
from app.models.lexical import (
    KnowledgeLexicalPosting as Posting,
)
from app.models.lexical import (
    KnowledgeLexicalTerm as Term,
)

logger = structlog.get_logger()
BATCH_SIZE = 48


def document_parts(tenant_id=None, kb_id=None, document_ids=None):
    """One row per readable active document, with only a matching part counted as built."""
    doc, state, member, release = (
        KnowledgeDocument,
        KnowledgeIndexState,
        KnowledgeIndexMember,
        KnowledgeIndexRelease,
    )
    count = case((state.active_release_id.is_(None), doc.chunk_count), else_=member.chunk_count)
    aligned = and_(
        Part.release_id.is_not_distinct_from(state.active_release_id),
        Part.source_version == doc.active_index_version,
        Part.source_sha256.is_not_distinct_from(doc.sha256),
        Part.expected_chunks == count,
    )
    query = (
        select(
            doc.tenant_id,
            doc.knowledge_base_id,
            doc.id.label("document_id"),
            doc.active_index_version.label("source_version"),
            doc.sha256.label("sha256"),
            state.active_release_id.label("release_id"),
            count.label("expected"),
            case((aligned, Part.status), else_="missing").label("status"),
            case((aligned, Part.indexed_chunks), else_=0).label("indexed"),
            case((aligned, Part.total_length), else_=0).label("length"),
        )
        .select_from(doc)
        .outerjoin(
            state,
            and_(
                state.tenant_id == doc.tenant_id, state.knowledge_base_id == doc.knowledge_base_id
            ),
        )
        .outerjoin(
            release,
            and_(
                release.id == state.active_release_id,
                release.tenant_id == doc.tenant_id,
                release.knowledge_base_id == doc.knowledge_base_id,
                release.status == "ready",
            ),
        )
        .outerjoin(
            member,
            and_(
                member.tenant_id == doc.tenant_id,
                member.knowledge_base_id == doc.knowledge_base_id,
                member.release_id == release.id,
                member.document_id == doc.id,
                member.source_version == doc.active_index_version,
                member.source_sha256.is_not_distinct_from(doc.sha256),
                member.status == "ready",
            ),
        )
        .outerjoin(
            Part,
            and_(
                Part.tenant_id == doc.tenant_id,
                Part.knowledge_base_id == doc.knowledge_base_id,
                Part.document_id == doc.id,
            ),
        )
        .where(
            doc.status == "ready",
            doc.active_index_version > 0,
            or_(state.active_release_id.is_(None), member.document_id.is_not(None)),
        )
    )
    if tenant_id is not None:
        query = query.where(doc.tenant_id == tenant_id)
    if kb_id is not None:
        query = query.where(doc.knowledge_base_id == kb_id)
    if document_ids:
        query = query.where(doc.id.in_(document_ids))
    return query


def coverage(db, tenant, kb):
    docs = document_parts(tenant, kb).subquery()
    return (
        db.execute(
            select(
                func.count().label("documents"),
                func.count().filter(docs.c.status == "ready").label("ready_documents"),
                func.count().filter(docs.c.status == "failed").label("failed_documents"),
                func.coalesce(func.sum(docs.c.indexed), 0).label("indexed_chunks"),
                func.coalesce(func.sum(docs.c.expected), 0).label("total_chunks"),
            ).select_from(docs)
        )
        .one()
        ._mapping
    )


def _next_document(db):
    docs = document_parts().subquery()
    return db.execute(
        select(docs.c.tenant_id, docs.c.knowledge_base_id, docs.c.document_id)
        .select_from(Config)
        .join(
            KnowledgeBase,
            and_(
                KnowledgeBase.tenant_id == Config.tenant_id,
                KnowledgeBase.id == Config.knowledge_base_id,
            ),
        )
        .join(
            docs,
            and_(
                docs.c.tenant_id == Config.tenant_id,
                docs.c.knowledge_base_id == Config.knowledge_base_id,
            ),
        )
        .where(
            Config.algorithm == ALGORITHM,
            KnowledgeBase.enabled.is_(True),
            docs.c.status.in_(("missing", "building")),
        )
        .order_by(
            Config.last_batch_at.asc().nulls_first(), docs.c.knowledge_base_id, docs.c.document_id
        )
        .limit(1)
        .with_for_update(of=KnowledgeBase, skip_locked=True)
    ).one_or_none()


def _write_batch(db, part, rows):
    scope = dict(
        tenant_id=part.tenant_id,
        knowledge_base_id=part.knowledge_base_id,
        document_id=part.document_id,
    )
    df = Counter()
    pending = []
    for row in rows:
        tf = frequencies(row.content)
        length = sum(tf.values())
        part.total_length += length
        df.update(tf.keys())
        for term, count in tf.items():
            pending.append(
                {
                    **scope,
                    "chunk_id": row.id,
                    "term": term,
                    "frequency": count,
                    "chunk_length": length,
                }
            )
            if len(pending) >= 500:
                db.execute(insert(Posting), pending)
                pending.clear()
    if pending:
        db.execute(insert(Posting), pending)
    if df:
        dialect_insert = pg_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
        stmt = dialect_insert(Term.__table__)
        stmt = stmt.on_conflict_do_update(
            index_elements=list(Term.__table__.primary_key.columns),
            set_={"chunk_frequency": Term.chunk_frequency + stmt.excluded.chunk_frequency},
        )
        db.execute(stmt, [{**scope, "term": term, "chunk_frequency": n} for term, n in df.items()])
    if rows:
        part.last_index = rows[-1].chunk_index
    part.indexed_chunks += len(rows)


def process_batch(factory=SessionLocal, *, size=BATCH_SIZE):
    with factory.begin() as db:
        if (
            db.scalar(select(Config.tenant_id).where(Config.algorithm == ALGORITHM).limit(1))
            is None
        ):
            return False
        key = _next_document(db)
        if key is None:
            return False
        tenant, kb, doc = key
        # Older writers may lock just the document. Wait before reading its current pointer.
        db.execute(
            select(KnowledgeDocument.id)
            .where(
                KnowledgeDocument.tenant_id == tenant,
                KnowledgeDocument.knowledge_base_id == kb,
                KnowledgeDocument.id == doc,
            )
            .with_for_update()
        )
        src = db.execute(document_parts(tenant, kb, [doc])).one_or_none()
        config = db.get(Config, (tenant, kb), populate_existing=True)
        if src is None or config is None or config.algorithm != ALGORITHM:
            return True
        config.last_batch_at = datetime.now(UTC)
        if src.status not in ("missing", "building"):
            return True
        if src.status == "missing":
            db.execute(
                delete(Part).where(
                    Part.tenant_id == tenant, Part.knowledge_base_id == kb, Part.document_id == doc
                )
            )
            part = Part(
                tenant_id=tenant,
                knowledge_base_id=kb,
                document_id=doc,
                release_id=src.release_id,
                source_version=src.source_version,
                source_sha256=src.sha256,
                expected_chunks=src.expected,
                status="building",
            )
            db.add(part)
            db.flush()
        else:
            part = db.get(Part, (tenant, kb, doc))
        chunk, scope = source_chunks(tenant, kb, doc, src.source_version, src.release_id)
        rows = db.execute(
            select(chunk.id, chunk.chunk_index, chunk.content)
            .where(*scope, chunk.chunk_index > part.last_index)
            .order_by(chunk.chunk_index)
            .limit(size + 1)
        ).all()
        last = len(rows) <= size
        batch = rows[:size]
        new_count = part.indexed_chunks + len(batch)
        if (last and new_count != src.expected) or (not last and new_count >= src.expected):
            part.status = "failed"
            return True
        try:
            with db.begin_nested():
                _write_batch(db, part, batch)
        except (ValueError, DataError) as exc:
            part.status = "failed"
            logger.warning(
                "lexical_document_failed", document_id=str(doc), error_type=type(exc).__name__
            )
            return True
        if last:
            part.status = "ready"
        return True
