"""Rank a bounded set of query terms against persisted document frequencies."""

import math
from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import Float, and_, case, cast, false, func, literal, or_, select, true

from app.knowledge.chinese_terms import ALGORITHM, frequencies
from app.knowledge.lexical_index import document_parts
from app.models.knowledge import KnowledgeDocument
from app.models.lexical import KnowledgeLexicalConfig as Config
from app.models.lexical import KnowledgeLexicalPosting as Posting
from app.models.lexical import KnowledgeLexicalTerm as Term


def query_words(query):
    return list(frequencies(query[:4000]))[:64]


def _weight(idf, avgdl):
    tf = Posting.frequency
    return (
        idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * Posting.chunk_length / func.nullif(avgdl, 0)))
    )


def _arm(scope, chunk, scores, limit):
    scores = scores.group_by(Posting.chunk_id).subquery()
    return (
        scope.join(scores, scores.c.chunk_id == chunk.id)
        .add_columns(literal("lexical").label("kind"), scores.c.raw_score)
        .order_by(scores.c.raw_score.desc(), chunk.id)
        .limit(limit)
    )


@dataclass(frozen=True)
class SharedCorpus:
    ready_ids: frozenset[UUID]
    average_length: float
    idf: dict[str, float]


def shared_corpus(db, tenant, kb_ids, words):
    """Compute statistics for complete, authorized KBs in one repeatable read snapshot."""
    parts = document_parts(tenant).where(KnowledgeDocument.knowledge_base_id.in_(kb_ids)).cte()
    kb = parts.c.knowledge_base_id
    complete = (
        select(kb, func.sum(parts.c.expected), func.sum(parts.c.length))
        .join(Config, and_(Config.tenant_id == tenant, Config.knowledge_base_id == kb))
        .where(Config.algorithm == ALGORITHM)
        .group_by(kb)
        .having(func.count().filter(parts.c.status != "ready") == 0, func.sum(parts.c.expected) > 0)
    )
    counts = db.execute(complete).all()
    if not counts:
        return SharedCorpus(frozenset(), 0.0, {})
    ready = frozenset(row[0] for row in counts)
    n = sum(int(row[1]) for row in counts)
    length = sum(int(row[2]) for row in counts)
    df = (
        select(Term.term, func.sum(Term.chunk_frequency))
        .join(parts, and_(parts.c.document_id == Term.document_id, kb == Term.knowledge_base_id))
        .where(
            Term.tenant_id == tenant,
            Term.knowledge_base_id.in_(ready),
            parts.c.status == "ready",
            Term.term.in_(words),
        )
        .group_by(Term.term)
    )
    weights = (
        {
            term: math.log1p((n - float(count) + 0.5) / (float(count) + 0.5))
            for term, count in db.execute(df)
        }
        if words
        else {}
    )
    return SharedCorpus(ready, length / n, weights)


def shared_candidates(scope, chunk, tenant, kb, corpus, limit):
    if not corpus.idf:
        return scope.where(false()).add_columns(literal("lexical"), literal(0.0))
    idf = case(corpus.idf, value=Posting.term, else_=0.0)
    scores = select(
        Posting.chunk_id, func.sum(_weight(idf, corpus.average_length)).label("raw_score")
    ).where(
        Posting.tenant_id == tenant,
        Posting.knowledge_base_id == kb,
        Posting.term.in_(list(corpus.idf)),
    )
    return _arm(scope, chunk, scores, limit)


def bm25_candidates(scope, chunk, tenant, kb, release_id, document_ids, query, limit, authorized):
    words = query_words(query)
    parts = document_parts(tenant, kb, document_ids).cte("lexical_documents")
    incomplete = or_(parts.c.status != "ready", parts.c.release_id.is_distinct_from(release_id))
    stats = (
        select(
            func.coalesce(func.sum(parts.c.expected), 0).label("n"),
            func.sum(parts.c.length).label("total_length"),
            func.count().filter(incomplete).label("missing"),
        )
        .select_from(parts)
        .where(authorized)
        .cte("lexical_corpus")
    )
    enabled = (
        select(Config.tenant_id)
        .where(
            Config.tenant_id == tenant,
            Config.knowledge_base_id == kb,
            Config.algorithm == ALGORITHM,
        )
        .exists()
    )
    ready = (
        select(and_(stats.c.n > 0, stats.c.missing == 0, enabled))
        .select_from(stats)
        .correlate(None)
        .scalar_subquery()
    )
    df = (
        select(Term.term, func.sum(Term.chunk_frequency).label("df"))
        .select_from(Term)
        .join(parts, parts.c.document_id == Term.document_id)
        .where(
            Term.tenant_id == tenant,
            Term.knowledge_base_id == kb,
            Term.term.in_(words),
            parts.c.status == "ready",
        )
        .group_by(Term.term)
        .cte("lexical_query_terms")
    )
    # k1=1.2 and b=0.75. Each posting already has the length of its chunk.
    avgdl = cast(stats.c.total_length, Float) / func.nullif(stats.c.n, 0)
    idf = func.ln(1.0 + (stats.c.n - df.c.df + 0.5) / (df.c.df + 0.5))
    weight = _weight(idf, avgdl)
    scores = (
        select(Posting.chunk_id, func.sum(weight).label("raw_score"))
        .select_from(Posting)
        .join(df, df.c.term == Posting.term)
        .join(parts, parts.c.document_id == Posting.document_id)
        .join(stats, true())
        .where(
            ready,
            Posting.tenant_id == tenant,
            Posting.knowledge_base_id == kb,
            Posting.term.in_(words),
        )
    )
    return ready, _arm(scope, chunk, scores, limit)
