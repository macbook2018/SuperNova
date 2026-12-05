from __future__ import annotations

import math
import re
import time
from collections import defaultdict
from dataclasses import dataclass
from functools import partial
from uuid import UUID, uuid4

from sqlalchemy import (
    Uuid,
    and_,
    case,
    func,
    insert,
    literal,
    literal_column,
    or_,
    select,
    text,
    union_all,
)
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, defer

from app.knowledge import rerank
from app.knowledge.bm25 import (
    SharedCorpus,
    bm25_candidates,
    query_words,
    shared_candidates,
    shared_corpus,
)
from app.knowledge.chinese_terms import ALGORITHM
from app.knowledge.embeddings import (
    EmbeddingConfig,
    embed_texts,
    embedding_config_fingerprint,
    resolve_embedding_config,
    resolve_snapshot_embedding_config,
)
from app.knowledge.evidence import (
    MIN_CONTEXT_TOKENS,
    PARENT_LIMIT,
    expanded_context,
    matched_context,
    neighbors,
)
from app.knowledge.followup import MAX_BASES, FollowupSearch, fuse_followup, subject_family
from app.knowledge.followup import MODE as FOLLOWUP_MODE
from app.knowledge.fusion import RRF_K, fuse_spaces, include_fallback
from app.knowledge.observations import observe_embedding_calls
from app.models.catalog import KnowledgeBase, Persona, PersonaKnowledgeBase
from app.models.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentIndexRevision,
    KnowledgeIndexChunk,
    KnowledgeIndexMember,
    KnowledgeIndexRelease,
    KnowledgeIndexState,
    KnowledgeUsageRecord,
)
from app.models.lexical import KnowledgeLexicalConfig
from app.models.rerank import PersonaRerankConfig


def _active_release(db: Session, tenant_id: UUID, kb_id: UUID) -> KnowledgeIndexRelease | None:
    state = db.execute(
        select(KnowledgeIndexState.active_release_id, KnowledgeIndexRelease)
        .outerjoin(
            KnowledgeIndexRelease,
            and_(
                KnowledgeIndexRelease.tenant_id == KnowledgeIndexState.tenant_id,
                KnowledgeIndexRelease.knowledge_base_id == KnowledgeIndexState.knowledge_base_id,
                KnowledgeIndexRelease.id == KnowledgeIndexState.active_release_id,
            ),
        )
        .where(
            KnowledgeIndexState.tenant_id == tenant_id,
            KnowledgeIndexState.knowledge_base_id == kb_id,
        )
        .execution_options(populate_existing=True)
    ).one_or_none()
    if state is None or state.active_release_id is None:
        return None
    release = state[1]
    if release is None or release.status != "ready":
        raise RuntimeError("knowledge_active_release_unavailable")
    return release


def _readable_bases(tenant_id: UUID, persona_id: UUID | None):
    statement = select(KnowledgeBase).where(
        KnowledgeBase.tenant_id == tenant_id,
        KnowledgeBase.enabled.is_(True),
    )
    if persona_id is not None:
        statement = (
            statement.join(
                PersonaKnowledgeBase,
                and_(
                    PersonaKnowledgeBase.tenant_id == KnowledgeBase.tenant_id,
                    PersonaKnowledgeBase.knowledge_base_id == KnowledgeBase.id,
                ),
            )
            .join(
                Persona,
                and_(
                    Persona.id == PersonaKnowledgeBase.persona_id,
                    Persona.tenant_id == PersonaKnowledgeBase.tenant_id,
                ),
            )
            .where(Persona.id == persona_id, Persona.enabled.is_(True))
        )
    return statement


def _legacy_profile_mismatch(tenant_id, kb_id, document_ids, fingerprint):
    # A legacy_unknown row freezes the reader known at checkpoint time, while a
    # generated row records the writer. Older documents without a row retain v1 behavior.
    revision = KnowledgeDocumentIndexRevision
    mismatch = (
        select(revision.document_id)
        .join(
            KnowledgeDocument,
            and_(
                KnowledgeDocument.tenant_id == revision.tenant_id,
                KnowledgeDocument.knowledge_base_id == revision.knowledge_base_id,
                KnowledgeDocument.id == revision.document_id,
                KnowledgeDocument.active_index_version == revision.index_version,
            ),
        )
        .where(
            revision.tenant_id == tenant_id,
            revision.knowledge_base_id == kb_id,
            KnowledgeDocument.status == "ready",
            revision.reader_fingerprint != fingerprint,
        )
    )
    if document_ids:
        mismatch = mismatch.where(revision.document_id.in_(document_ids))
    return mismatch.correlate(None).exists()


def _active_chunk_scope(tenant_id, kb_id, release_id, persona_id):
    chunk = KnowledgeIndexChunk if release_id is not None else KnowledgeChunk
    document_join = and_(
        KnowledgeDocument.id == chunk.document_id,
        KnowledgeDocument.tenant_id == chunk.tenant_id,
        KnowledgeDocument.knowledge_base_id == chunk.knowledge_base_id,
    )
    authorized = _readable_bases(tenant_id, persona_id).where(KnowledgeBase.id == kb_id).exists()
    scope = (
        select(chunk.id.label("chunk_id"))
        .join(KnowledgeDocument, document_join)
        .where(
            chunk.tenant_id == tenant_id,
            chunk.knowledge_base_id == kb_id,
            KnowledgeDocument.status == "ready",
            authorized,
        )
    )
    if release_id is None:
        scope = scope.where(chunk.index_version == KnowledgeDocument.active_index_version)
    else:
        scope = scope.join(
            KnowledgeIndexMember,
            and_(
                KnowledgeIndexMember.release_id == chunk.release_id,
                KnowledgeIndexMember.tenant_id == chunk.tenant_id,
                KnowledgeIndexMember.knowledge_base_id == chunk.knowledge_base_id,
                KnowledgeIndexMember.document_id == chunk.document_id,
            ),
        ).where(
            chunk.release_id == release_id,
            KnowledgeIndexMember.status == "ready",
            KnowledgeIndexMember.source_version == KnowledgeDocument.active_index_version,
            KnowledgeIndexMember.source_sha256.is_not_distinct_from(KnowledgeDocument.sha256),
        )
    return chunk, document_join, scope, authorized


def _ranked_candidates(
    db: Session,
    tenant_id: UUID,
    kb_id: UUID,
    release_id: UUID | None,
    document_ids: list[UUID] | None,
    query_vector: list[float],
    query: str,
    limit: int,
    persona_id: UUID | None = None,
    mismatched=None,
    lexical_enabled=False,
    corpus: SharedCorpus | None = None,
):
    chunk, document_join, scope, authorized = _active_chunk_scope(
        tenant_id, kb_id, release_id, persona_id
    )
    if document_ids:
        scope = scope.where(chunk.document_id.in_(document_ids))

    # One PostgreSQL statement gives both ranking branches the same MVCC snapshot,
    # including during a concurrent release activation or legacy document reindex.
    guard = None
    if mismatched is not None:
        # A v1 worker may activate a different embedding space during the external
        # query call. Validate once in the candidate statement's MVCC snapshot.
        guard = select(mismatched.label("changed")).cte("legacy_profile_guard")
        scope = scope.where(~select(guard.c.changed).scalar_subquery())
    distance = chunk.embedding.cosine_distance(query_vector)
    vector = scope.add_columns(literal("vector").label("kind"), distance.label("raw_score"))
    similarity = func.similarity(chunk.content, query)
    lexical = scope.add_columns(literal("lexical").label("kind"), similarity.label("raw_score"))
    method = literal("pg_trgm")
    vector_order = (distance.asc(), chunk.id) if corpus is not None else (distance.asc(),)
    arms = [vector.order_by(*vector_order).limit(limit)]
    if corpus is not None:
        if kb_id in corpus.ready_ids:
            method = literal(ALGORITHM)
            arms.append(shared_candidates(scope, chunk, tenant_id, kb_id, corpus, limit))
        else:
            arms.append(
                lexical.where(similarity > 0.01).order_by(similarity.desc(), chunk.id).limit(limit)
            )
    elif lexical_enabled:
        ready, bm25_arm = bm25_candidates(
            scope, chunk, tenant_id, kb_id, release_id, document_ids, query, limit, authorized
        )
        method = case((ready, ALGORITHM), else_="pg_trgm")
        arms.append(bm25_arm)
        lexical = lexical.where(~ready)
    if corpus is None:
        arms.append(lexical.where(similarity > 0.01).order_by(similarity.desc()).limit(limit))
    if guard is not None:
        arms.append(
            select(literal(None, Uuid), literal("profile_changed"), literal(0.0)).where(
                guard.c.changed
            )
        )
    candidates = union_all(*arms).subquery()
    rows = db.execute(
        select(chunk, KnowledgeDocument, candidates.c.kind, candidates.c.raw_score, method)
        .select_from(candidates)
        .options(defer(chunk.embedding))
        .outerjoin(chunk, chunk.id == candidates.c.chunk_id)
        .outerjoin(KnowledgeDocument, document_join)
        .execution_options(populate_existing=True)
    ).all()
    if any(kind == "profile_changed" for _, _, kind, _, _ in rows):
        raise ValueError("index_embedding_profile_changed")
    return rows


@dataclass(frozen=True)
class ReadProfile:
    release_id: UUID | None
    fingerprint: str
    config: EmbeddingConfig

    @property
    def space(self):
        # The fingerprint includes the provider ID and source (platform/BYOK).
        # Config equality also notices a credential rotation within this request.
        return self.fingerprint, self.config


def _read_profile(db, tenant_id, kb, document_ids=None):
    release = _active_release(db, tenant_id, kb.id)
    if release is not None:
        config = resolve_snapshot_embedding_config(
            db, kb, release.config_json.get("embedding_profile"), release.embedding_fingerprint
        )
        return ReadProfile(release.id, release.embedding_fingerprint, config)
    config = resolve_embedding_config(db, kb)
    fingerprint = embedding_config_fingerprint(kb, config)
    if db.scalar(select(_legacy_profile_mismatch(tenant_id, kb.id, document_ids, fingerprint))):
        raise ValueError("index_embedding_profile_changed")
    return ReadProfile(None, fingerprint, config)


def _embed_query(db, tenant_id, kb, profile, query):
    with observe_embedding_calls(
        db,
        tenant_id=tenant_id,
        knowledge_base_id=kb.id,
        release_id=profile.release_id,
        operation="query_embedding",
    ):
        embedded = embed_texts(profile.config, [query])
    if len(embedded.vectors) != 1:
        raise RuntimeError("query_embedding_failed")
    return embedded


def _candidate_hits(
    db,
    tenant_id,
    kb,
    query,
    profile,
    query_vector,
    limit,
    threshold,
    document_ids,
    persona_id,
    *,
    lexical_enabled=False,
    corpus=None,
    retain=None,
):
    release_id = profile.release_id
    # The multi-KB reader validates every profile in a repeatable read snapshot.
    mismatch = None
    if release_id is None and corpus is None:
        mismatch = _legacy_profile_mismatch(tenant_id, kb.id, document_ids, profile.fingerprint)
    candidate_limit = min(100, max(limit * 4, 30 if corpus is not None else 20))
    rows = _ranked_candidates(
        db,
        tenant_id,
        kb.id,
        release_id,
        document_ids,
        query_vector,
        query,
        candidate_limit,
        persona_id,
        mismatch,
        lexical_enabled,
        corpus,
    )
    by_kind: dict[str, list] = {"vector": [], "lexical": []}
    lexical_method = rows[0][4] if rows else "pg_trgm"
    for chunk, document, kind, raw_score, _method in rows:
        similarity = 1.0 - float(raw_score) if kind == "vector" else float(raw_score)
        if math.isfinite(similarity):
            by_kind[kind].append((similarity, chunk, document))

    merged: dict[UUID, dict] = {}
    for kind, candidates in by_kind.items():
        candidates.sort(key=lambda row: (-row[0], row[1].id))
        for rank, (similarity, chunk, document) in enumerate(candidates, start=1):
            item = merged.setdefault(
                chunk.id,
                {
                    "chunk": chunk,
                    "document": document,
                    "rrf": 0.0,
                    "score": 0.0,
                    "vector_rank": None,
                    "lexical_rank": None,
                },
            )
            item["rrf"] += 1.0 / (RRF_K + rank)
            threshold_score = similarity
            if kind == "lexical" and lexical_method == ALGORITHM:
                item["bm25_score"] = similarity
                threshold_score = similarity / (1.0 + similarity)
            item["score"] = max(item["score"], min(1.0, threshold_score))
            item[f"{kind}_rank"] = rank
            item[f"{kind}_score"] = similarity

    ranked = [item for item in merged.values() if item["score"] >= threshold]
    if corpus is None:
        ranked.sort(key=lambda item: item["rrf"], reverse=True)
        ranked = ranked[:retain or limit]
    hits = []
    for item in ranked:
        chunk = item["chunk"]
        document = item["document"]
        metadata = dict(chunk.metadata_json or {})
        if lexical_enabled or corpus is not None:
            metadata["lexical_method"] = lexical_method
            if corpus is None:
                metadata["rrf_score"] = round(item["rrf"], 8)
            if "bm25_score" in item:
                metadata["bm25_score"] = round(item["bm25_score"], 6)
            else:
                metadata.pop("bm25_score", None)
        if release_id is not None:
            metadata["index_release_id"] = str(release_id)
        hits.append(
            {
                "chunk_id": chunk.id,
                "release_id": release_id,
                "document_index_version": document.active_index_version,
                "document_id": document.id,
                "document_name": document.original_filename,
                "source_type": document.source_type,
                "source_url": document.source_url,
                "page_number": metadata.get("page_number"),
                "sheet_name": metadata.get("sheet_name"),
                "slide_number": metadata.get("slide_number"),
                "chunk_index": chunk.chunk_index,
                "score": round(float(item["score"]), 6),
                "vector_rank": item["vector_rank"],
                "lexical_rank": item["lexical_rank"],
                "snippet": chunk.content[:700],
                "content": chunk.content,
                "metadata": metadata,
                "rrf_score": item["rrf"],
                "vector_score": item.get("vector_score"),
                "lexical_score": item.get("lexical_score"),
                "lexical_method": lexical_method,
            }
        )

    return hits


def retrieve_knowledge_base(
    db: Session,
    *,
    tenant_id: UUID,
    knowledge_base: KnowledgeBase,
    query: str,
    top_k: int | None = None,
    score_threshold: float | None = None,
    document_ids: list[UUID] | None = None,
    record_usage: bool = True,
    persona_id: UUID | None = None,
) -> list[dict]:
    if knowledge_base.tenant_id != tenant_id or not knowledge_base.enabled:
        return []
    ready_count = db.scalar(
        select(func.count(KnowledgeDocument.id)).where(
            KnowledgeDocument.tenant_id == tenant_id,
            KnowledgeDocument.knowledge_base_id == knowledge_base.id,
            KnowledgeDocument.status == "ready",
            KnowledgeDocument.active_index_version > 0,
        )
    )
    if not ready_count:
        return []

    started = time.monotonic()
    profile = _read_profile(db, tenant_id, knowledge_base, document_ids)
    embedded = _embed_query(db, tenant_id, knowledge_base, profile, query)
    limit = max(1, min(top_k or knowledge_base.retrieval_top_k, 20))
    threshold = (
        score_threshold if score_threshold is not None else knowledge_base.retrieval_score_threshold
    )
    config = db.get(KnowledgeLexicalConfig, (tenant_id, knowledge_base.id), populate_existing=True)
    hits = _candidate_hits(
        db,
        tenant_id,
        knowledge_base,
        query,
        profile,
        embedded.vectors[0],
        limit,
        threshold,
        document_ids,
        persona_id,
        lexical_enabled=config is not None and config.algorithm == ALGORITHM,
    )
    if record_usage:
        db.add(
            KnowledgeUsageRecord(
                id=uuid4(),
                tenant_id=tenant_id,
                knowledge_base_id=knowledge_base.id,
                document_id=None,
                operation="retrieval",
                embedding_model_name=profile.config.model_name,
                input_tokens=embedded.input_tokens,
                request_count=embedded.request_count,
                storage_bytes=0,
                chunk_count=len(hits),
                latency_ms=max(0, int((time.monotonic() - started) * 1000)),
                status="succeeded" if embedded.usage_known else "usage_unknown",
            )
        )
        db.commit()
    return hits


def _source_rows(db, tenant_id, persona_id, kb_ids):
    doc = KnowledgeDocument
    statement = (
        _readable_bases(tenant_id, persona_id)
        .add_columns(
            func.count(doc.id),
            func.count(doc.id).filter(doc.status == "ready", doc.active_index_version > 0),
        )
        .outerjoin(
            doc,
            and_(
                doc.tenant_id == tenant_id,
                doc.knowledge_base_id == KnowledgeBase.id,
                doc.status != "deleted",
            ),
        )
        .where(KnowledgeBase.id.in_(kb_ids))
        .group_by(KnowledgeBase.id)
        .order_by(KnowledgeBase.id)
        .execution_options(populate_existing=True)
    )
    for kb, documents, ready in db.execute(statement):
        if documents and not ready:
            raise RuntimeError("knowledge_base_documents_not_ready")
        if ready:
            yield kb, _read_profile(db, tenant_id, kb)


def _record_shared_embedding(db, tenant_id, kb_id, profile, embedded, started):
    # Charge one physical success to the KB that issued it. An administrator may
    # have deleted that KB while the provider was processing the query.
    table = KnowledgeUsageRecord.__table__
    values = {
        "id": uuid4(),
        "tenant_id": tenant_id,
        "knowledge_base_id": kb_id,
        "operation": "query_embedding",
        "embedding_model_name": profile.config.model_name,
        "input_tokens": embedded.input_tokens,
        "request_count": embedded.request_count,
        "storage_bytes": 0,
        "chunk_count": 0,
        "latency_ms": int((time.monotonic() - started) * 1000),
        "status": "succeeded" if embedded.usage_known else "usage_unknown",
    }
    source = (
        select(*(literal(value, table.c[key].type) for key, value in values.items()))
        .select_from(KnowledgeBase)
        .where(KnowledgeBase.tenant_id == tenant_id, KnowledgeBase.id == kb_id)
        .with_for_update(read=True, key_share=True)
    )
    db.execute(insert(table).from_select(list(values), source))


def _rank_snapshot(db, tenant_id, persona_id, query, sources, vectors, widen, single):
    by_space = defaultdict(list)
    for kb, profile in sources:
        by_space[profile.space].append((kb, profile))
    words = None
    pools, limits, visits = [], {}, {}
    for space, members in by_space.items():
        ids = [kb.id for kb, _ in members]
        # Default-only workspaces need neither Chinese tokenization nor corpus scans.
        enabled = db.scalars(
            select(KnowledgeLexicalConfig.knowledge_base_id).where(
                KnowledgeLexicalConfig.tenant_id == tenant_id,
                KnowledgeLexicalConfig.knowledge_base_id.in_(ids),
                KnowledgeLexicalConfig.algorithm == ALGORITHM,
            )
        ).all()
        corpus = SharedCorpus(frozenset(), 0.0, {})
        if enabled and not single:
            if words is None:
                words = query_words(query)
            corpus = shared_corpus(db, tenant_id, enabled, words)
        pool = []
        for kb, profile in members:
            started = time.monotonic()
            limits[kb.id] = kb.retrieval_top_k
            hits = _candidate_hits(
                db,
                tenant_id,
                kb,
                query,
                profile,
                vectors[space],
                kb.retrieval_top_k,
                kb.retrieval_score_threshold,
                None,
                persona_id,
                corpus=None if single else corpus,
                lexical_enabled=kb.id in enabled,
                retain=rerank.CANDIDATE_LIMIT if widen else None,
            )
            for hit in hits:
                hit.update(knowledge_base_id=kb.id, knowledge_base_name=kb.name)
            pool.extend(hits)
            # Every visited KB gets one logical retrieval. Physical usage was recorded once.
            visits[kb.id] = KnowledgeUsageRecord(
                tenant_id=tenant_id,
                knowledge_base_id=kb.id,
                operation="retrieval",
                embedding_model_name=profile.config.model_name,
                input_tokens=0,
                request_count=0,
                storage_bytes=0,
                chunk_count=0,
                latency_ms=int((time.monotonic() - started) * 1000),
                status="succeeded",
            )
        pools.append(pool)
    if single and limits:
        pool = pools[0]
        fallback = pool[:next(iter(limits.values()))]
    else:
        fallback = fuse_spaces(pools, limits)
        pool = []
        if widen and limits:
            # The wider ranking must not overwrite the original group ranks on fallback.
            wider = [[hit.copy() for hit in group] for group in pools]
            pool = include_fallback(
                fuse_spaces(wider, dict.fromkeys(limits, rerank.CANDIDATE_LIMIT)),
                fallback, rerank.CANDIDATE_LIMIT,
            )
    return fallback, pool, limits, visits


def _pool_is_current(db, tenant_id, persona_id, candidates, before_query=None):
    by_source = defaultdict(dict)
    for hit in candidates:
        release = hit["metadata"].get("index_release_id")
        by_source[hit["knowledge_base_id"], UUID(release) if release else None][
            hit["chunk_id"]
        ] = hit["content"]
    for (kb_id, release_id), expected in by_source.items():
        if before_query is not None:
            before_query()
        chunk, _, scope, _ = _active_chunk_scope(tenant_id, kb_id, release_id, persona_id)
        rows = db.execute(scope.add_columns(chunk.content).where(chunk.id.in_(expected))
                          .with_for_update(read=True, of=(KnowledgeDocument, chunk)))
        if dict(rows.all()) != expected:
            return False
    return True


def _select_reranked(pool, scores, limits):
    counts = defaultdict(int)
    selected = []
    for index in sorted(range(len(pool)), key=lambda i: -scores[i]):
        hit = pool[index]
        kb_id = hit["knowledge_base_id"]
        if counts[kb_id] < limits[kb_id]:
            selected.append(dict(hit, rerank_score=scores[index], retrieval_rank=index + 1))
            counts[kb_id] += 1
            if len(selected) == max(limits.values()):
                break
    return selected


def _binding_versions(db, tenant_id, persona_id, kb_ids=None, *, lock=False):
    state = KnowledgeIndexState
    query = (
        _readable_bases(tenant_id, persona_id)
        .outerjoin(
            state, and_(state.tenant_id == tenant_id, state.knowledge_base_id == KnowledgeBase.id)
        )
        .with_only_columns(
            KnowledgeBase.id, KnowledgeBase.updated_at, state.active_release_id, state.generation
        )
        .order_by(KnowledgeBase.id)
    )
    if kb_ids is not None:
        query = query.where(KnowledgeBase.id.in_(kb_ids))
    if lock:
        # Exclude concurrent unbinding, disable and publication for this short final commit.
        query = query.with_for_update(read=True, of=(KnowledgeBase, Persona, PersonaKnowledgeBase))
    return db.execute(query).all()


def _ranking_current(db, tenant_id, persona_id, scope, bindings, evidence):
    return _binding_versions(
        db, tenant_id, persona_id, scope, lock=True
    ) == bindings and _pool_is_current(db, tenant_id, persona_id, evidence)


def _source_contains(source, term):
    if term[0].isdigit() and not re.search(r"[a-z]", term):
        parts = re.fullmatch(r"([\d.]+)\s*([^\d\s].*)", term)
        pattern = re.escape(term)
        if parts:
            pattern = re.escape(parts[1]) + r"\s*" + re.escape(parts[2])
        return source.regexp_match(r"(?<![0-9.])" + pattern + r"(?![0-9])")
    if term.isascii() and any(c.isalnum() for c in term):
        # AX-1 must not match AX-10 or AX-1-Pro.
        return source.regexp_match(
            r"(?<![a-z0-9])" + re.escape(term) + r"(?![a-z0-9]|[-_./+][a-z0-9])"
        )
    return func.strpos(source, term) > 0


def _scoped_subject(content, heading, filename, term):
    family = subject_family(term)
    if not family:
        return _source_contains(func.concat_ws(" ", filename, heading, content), term)

    # A combined manual title cannot assign its unspecified passages to either edition.
    def unique_label(label):
        rest = func.regexp_replace(label, re.escape(term), "", "g")
        return and_(_source_contains(label, term), ~rest.regexp_match(family))

    return or_(
        _source_contains(content, term),
        and_(
            ~content.regexp_match(family),
            or_(
                unique_label(heading),
                and_(~heading.regexp_match(family), unique_label(filename)),
            ),
        ),
    )


def _normalized_source(value):
    return func.lower(func.normalize(func.coalesce(value, ""), literal_column("NFKC")))


def _followup_rows(db, tenant_id, persona_id, plan, sources):
    # One local statement reads only current, bound documents in the ranking snapshot.
    arms = []
    for kb, profile in sources:
        chunk, _, scope, _ = _active_chunk_scope(tenant_id, kb.id, profile.release_id, persona_id)
        heading = _normalized_source(chunk.metadata_json["index_prefix"].as_string())
        content = _normalized_source(chunk.content)
        filename = _normalized_source(KnowledgeDocument.original_filename)
        body = func.concat_ws(" ", heading, content)
        score = func.word_similarity(plan.query, func.concat_ws(" ", filename, body))

        arms.append(
            scope.add_columns(
                chunk.knowledge_base_id,
                literal(kb.name).label("knowledge_base_name"),
                chunk.document_id,
                chunk.chunk_index,
                chunk.content,
                chunk.metadata_json.label("metadata"),
                literal(profile.release_id, Uuid).label("release_id"),
                KnowledgeDocument.active_index_version.label("document_index_version"),
                KnowledgeDocument.original_filename.label("document_name"),
                KnowledgeDocument.source_url,
                KnowledgeDocument.source_type,
                score.label("score"),
            )
            .where(
                *(_scoped_subject(content, heading, filename, s) for s in plan.subjects),
                or_(*(func.strpos(body, term) > 0 for term in plan.focus)),
                score >= kb.retrieval_score_threshold,
            )
            .order_by(score.desc(), chunk.id)
            .limit(min(20, kb.retrieval_top_k * 2))
        )
    candidates = union_all(*arms).subquery()
    rows = db.execute(
        select(candidates).order_by(candidates.c.score.desc(), candidates.c.chunk_id).limit(40)
    ).mappings()
    hits = []
    for row in rows:
        meta = dict(row["metadata"] or {})
        if row.release_id is not None:
            meta["index_release_id"] = str(row.release_id)
        hits.append(
            {
                **row,
                "metadata": meta,
                "snippet": row.content[:700],
                **{k: meta.get(k) for k in ("page_number", "sheet_name", "slide_number")},
            }
        )
    return hits


def _timed_followup_read(db, plan, read):
    """Run optional SQL under the remaining total budget, preserving the original transaction."""
    started = time.monotonic()
    try:
        with db.begin_nested():
            previous = int(
                db.scalar(text("SELECT setting FROM pg_settings WHERE name = 'statement_timeout'"))
            )

            def limit_statement():
                elapsed = plan.spent_ms + (time.monotonic() - started) * 1000
                remaining = int(plan.timeout_ms - elapsed)
                if remaining < 1:
                    raise TimeoutError
                timeout = min(previous, remaining) if previous else remaining
                db.execute(select(func.set_config("statement_timeout", str(timeout), True)))

            limit_statement()
            result = read(limit_statement)
            db.execute(select(func.set_config("statement_timeout", str(previous), True)))
    except TimeoutError:
        plan.status = "timeout"
        return None
    except DBAPIError as exc:
        if exc.connection_invalidated:
            raise
        plan.status = "timeout" if getattr(exc.orig, "sqlstate", None) == "57014" else "unavailable"
        return None
    finally:
        plan.spent_ms += (time.monotonic() - started) * 1000
    if plan.spent_ms > plan.timeout_ms:
        plan.status = "timeout"
        return None
    return result


def _local_followup(db, tenant_id, persona_id, plan, sources):
    plan.candidate_count = 0
    if not sources:
        plan.status = "no_match"
        return []
    if len(sources) > MAX_BASES:
        plan.status = "budget_exceeded"
        return []
    hits = _timed_followup_read(
        db, plan, lambda _: _followup_rows(db, tenant_id, persona_id, plan, sources)
    )
    if hits is None:
        return []
    plan.candidate_count = len(hits)
    plan.status = "applied" if hits else "no_match"
    return hits


def _check_followup(db, tenant_id, persona_id, plan, supplemental, before_query):
    # The final transaction holds the Persona read lock while rechecking the local results.
    enabled = db.scalar(
        select(Persona.id).where(
            Persona.tenant_id == tenant_id,
            Persona.id == persona_id,
            Persona.enabled.is_(True),
            Persona.knowledge_query_mode == FOLLOWUP_MODE,
            Persona.knowledge_query_history_tokens == plan.history_tokens,
            Persona.knowledge_query_timeout_ms == plan.timeout_ms,
        )
    )
    if not enabled:
        return "policy_changed"
    if not _pool_is_current(db, tenant_id, persona_id, supplemental, before_query):
        return "source_changed"
    return "applied"


def _finish_ranking(
    db, ranked, visits, status=None, *, followup=None, supplemental=(), limits=None
):
    if status:
        for hit in ranked:
            hit["rerank_status"] = status
    if supplemental:
        tenant_id, persona_id, plan = followup
        valid = _timed_followup_read(
            db, plan, partial(_check_followup, db, tenant_id, persona_id, plan, supplemental)
        )
        if valid == "applied":
            ranked = fuse_followup(ranked, supplemental, limits)
        else:
            plan.status, plan.candidate_count = valid or plan.status, 0
    for hit in ranked:
        visits[hit["knowledge_base_id"]].chunk_count += 1
    db.add_all(visits.values())
    return ranked


def _cross_kb_hits(db, tenant_id, persona_id, query, kb_ids, revision=None, followup=None):
    vectors = {}
    spent = False
    # Legacy single-KB and multi-KB ranking have different tie and scoring semantics.
    single = (revision is not None or followup is not None) and len(kb_ids) == 1
    for _attempt in range(2):
        if revision is not None:
            kb_ids = [row[0] for row in _binding_versions(db, tenant_id, persona_id)]
        for kb_id in kb_ids:
            for kb, profile in _source_rows(db, tenant_id, persona_id, [kb_id]):
                if profile.space not in vectors:
                    started = time.monotonic()
                    embedded = _embed_query(db, tenant_id, kb, profile, query)
                    _record_shared_embedding(db, tenant_id, kb.id, profile, embedded, started)
                    db.commit()
                    vectors[profile.space] = embedded.vectors[0]
        db.commit()
        version_scope = None if revision is not None else kb_ids
        with db.begin():
            if db.get_bind().dialect.name == "postgresql":
                db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
            bindings = _binding_versions(db, tenant_id, persona_id, version_scope)
            if revision is not None and [row[0] for row in bindings] != kb_ids:
                continue
            sources = list(_source_rows(db, tenant_id, persona_id, kb_ids))
            if any(profile.space not in vectors for _, profile in sources):
                continue
            ranked, pool, limits, visits = _rank_snapshot(
                db,
                tenant_id,
                persona_id,
                query,
                sources,
                vectors,
                revision is not None,
                single and len(kb_ids) == 1,
            )
            supplemental = (
                _local_followup(db, tenant_id, persona_id, followup, sources) if followup else []
            )
        evidence = pool + ranked if revision is not None else []
        if followup and revision is None:
            evidence = ranked
        finish = partial(
            _finish_ranking,
            db,
            visits=visits,
            followup=(tenant_id, persona_id, followup),
            supplemental=supplemental,
            limits=limits,
        )
        scope = {hit["knowledge_base_id"] for hit in pool}

        current = partial(
            _ranking_current, db, tenant_id, persona_id, version_scope, bindings, evidence
        )
        with db.begin():
            if not current():
                continue
            if revision is None or not pool:
                return finish(ranked)
            if spent:
                return finish(ranked, status="configuration_changed")
            route, reason = rerank.authorized_route(db, tenant_id, persona_id, revision, scope)
            if route is None:
                return finish(ranked, status=reason)
            attempt = rerank.start_attempt(db, tenant_id, persona_id, route, "retrieval", len(pool))
        spent = True
        outcome, _ = rerank.finish_attempt(db, attempt, route, query, [h["content"] for h in pool])
        with db.begin():
            if not current():
                continue
            active, reason = rerank.authorized_route(db, tenant_id, persona_id, revision, scope)
            if active != route:
                return finish(ranked, status=reason or "configuration_changed")
            if outcome.scores:
                ranked = _select_reranked(pool, outcome.scores, limits)
            return finish(ranked, status=outcome.status)
    raise RuntimeError("knowledge_retrieval_configuration_changed")


def _evidence_windows(db, tenant_id, persona_id, hits):
    # One statement rechecks permissions, publication and source version after ranking/rerank.
    # Limit the read to indexed positions near the final seeds, including for very long sections.
    positions = defaultdict(lambda: defaultdict(set))
    for hit in hits:
        i = hit["chunk_index"]
        doc = hit["document_id"], hit["document_index_version"]
        positions[hit["knowledge_base_id"], hit["release_id"]][doc].update(
            range(max(0, i - PARENT_LIMIT), i + PARENT_LIMIT + 1)
        )
    context_enabled = (
        select(Persona.id)
        .where(
            Persona.tenant_id == tenant_id,
            Persona.id == persona_id,
            Persona.knowledge_context_mode == "section_window",
        )
        .exists()
    )
    arms = []
    for (kb_id, release), docs in positions.items():
        chunk, _, scope, _ = _active_chunk_scope(tenant_id, kb_id, release, persona_id)
        state = select(KnowledgeIndexState.knowledge_base_id).where(
            KnowledgeIndexState.tenant_id == tenant_id,
            KnowledgeIndexState.knowledge_base_id == kb_id,
            KnowledgeIndexState.active_release_id.is_not(None),
        )
        if release is None:
            published = ~state.exists()
        else:
            published = (
                state.join(
                    KnowledgeIndexRelease,
                    KnowledgeIndexRelease.id == KnowledgeIndexState.active_release_id,
                )
                .where(
                    KnowledgeIndexRelease.id == release,
                    KnowledgeIndexRelease.tenant_id == tenant_id,
                    KnowledgeIndexRelease.knowledge_base_id == kb_id,
                    KnowledgeIndexRelease.status == "ready",
                )
                .exists()
            )
        name = (
            select(KnowledgeBase.name)
            .where(KnowledgeBase.tenant_id == tenant_id, KnowledgeBase.id == kb_id)
            .scalar_subquery()
        )
        arms.append(
            scope.add_columns(
                chunk.knowledge_base_id,
                chunk.document_id,
                chunk.chunk_index,
                chunk.content,
                chunk.metadata_json.label("metadata"),
                literal(release, Uuid).label("release_id"),
                KnowledgeDocument.active_index_version.label("document_index_version"),
                KnowledgeDocument.original_filename.label("document_name"),
                KnowledgeDocument.source_url,
                KnowledgeDocument.source_type,
                name.label("knowledge_base_name"),
            ).where(
                published,
                context_enabled,
                or_(
                    *(
                        and_(
                            chunk.document_id == doc_id,
                            KnowledgeDocument.active_index_version == version,
                            chunk.chunk_index.in_(indexes),
                        )
                        for (doc_id, version), indexes in docs.items()
                    )
                ),
            )
        )
    if not arms:
        return []
    by_document = defaultdict(dict)
    for row in db.execute(union_all(*arms)).mappings():
        key = (row.knowledge_base_id, row.document_id, row.document_index_version, row.release_id)
        by_document[key][row.chunk_index] = row
    windows = []
    for hit in hits:
        key = (
            hit["knowledge_base_id"],
            hit["document_id"],
            hit["document_index_version"],
            hit["release_id"],
        )
        rows = by_document[key]
        seed = rows.get(hit["chunk_index"])
        if seed is None or seed.chunk_id != hit["chunk_id"] or seed.content != hit["content"]:
            continue
        # Keep the scores produced by ranking, but use the current document and location metadata.
        meta = dict(seed["metadata"] or {})
        for field in ("lexical_method", "bm25_score", "rrf_score"):
            if field in hit["metadata"]:
                meta[field] = hit["metadata"][field]
        if seed.release_id:
            meta["index_release_id"] = str(seed.release_id)
        anchor = {
            **hit,
            **seed,
            "metadata": meta,
            **{k: meta.get(k) for k in ("page_number", "sheet_name", "slide_number")},
        }
        windows.append((anchor, neighbors(seed, rows)))
    return windows


def retrieve_persona_context(
    db: Session,
    *,
    tenant_id: UUID,
    persona_id: UUID,
    query: str,
    max_context_chars: int = 14000,
    context_token_budget: int | None = None,
    followup: FollowupSearch | None = None,
) -> tuple[str, list[dict]]:
    if context_token_budget is not None and context_token_budget <= MIN_CONTEXT_TOKENS:
        if followup:
            followup.status = "budget_exceeded"
        return "", []
    readable = _readable_bases(tenant_id, persona_id)
    knowledge_bases = db.scalars(readable.order_by(KnowledgeBase.id)).all()
    if not knowledge_bases:
        if followup:
            followup.status = "no_match"
        return "", []
    policy = db.get(PersonaRerankConfig, (tenant_id, persona_id), populate_existing=True)
    if len(knowledge_bases) > 1 or policy is not None or followup:
        candidates = _cross_kb_hits(
            db, tenant_id, persona_id, query, [kb.id for kb in knowledge_bases],
            policy.revision if policy is not None else None,
            followup=followup,
        )
    else:
        knowledge_base = knowledge_bases[0]
        document_count = db.scalar(
            select(func.count(KnowledgeDocument.id)).where(
                KnowledgeDocument.tenant_id == tenant_id,
                KnowledgeDocument.knowledge_base_id == knowledge_base.id,
                KnowledgeDocument.status != "deleted",
            )
        )
        ready_count = db.scalar(
            select(func.count(KnowledgeDocument.id)).where(
                KnowledgeDocument.tenant_id == tenant_id,
                KnowledgeDocument.knowledge_base_id == knowledge_base.id,
                KnowledgeDocument.status == "ready",
                KnowledgeDocument.active_index_version > 0,
            )
        )
        if document_count and not ready_count:
            raise RuntimeError("knowledge_base_documents_not_ready")
        hits = retrieve_knowledge_base(
            db,
            tenant_id=tenant_id,
            knowledge_base=knowledge_base,
            query=query,
            top_k=knowledge_base.retrieval_top_k,
            score_threshold=knowledge_base.retrieval_score_threshold,
            record_usage=True,
            persona_id=persona_id,
        )
        for hit in hits:
            hit["knowledge_base_id"] = knowledge_base.id
            hit["knowledge_base_name"] = knowledge_base.name
        candidates = hits
    if context_token_budget is None:
        return matched_context(candidates, max_context_chars)
    windows = _evidence_windows(db, tenant_id, persona_id, candidates)
    return expanded_context(windows, query, context_token_budget, max_context_chars)
