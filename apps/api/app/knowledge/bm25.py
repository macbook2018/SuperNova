"""Rank a bounded set of query terms against persisted document frequencies."""

from sqlalchemy import Float, and_, cast, func, literal, or_, select, true

from app.knowledge.chinese_terms import ALGORITHM, frequencies
from app.knowledge.lexical_index import document_parts
from app.models.lexical import KnowledgeLexicalConfig as Config
from app.models.lexical import KnowledgeLexicalPosting as Posting
from app.models.lexical import KnowledgeLexicalTerm as Term


def bm25_candidates(scope, chunk, tenant, kb, release_id, document_ids, query, limit, authorized):
    words = list(frequencies(query[:4000]))[:64]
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
    tf = Posting.frequency
    weight = (
        idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * Posting.chunk_length / func.nullif(avgdl, 0)))
    )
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
        .group_by(Posting.chunk_id)
        .subquery()
    )
    arm = (
        scope.join(scores, scores.c.chunk_id == chunk.id)
        .add_columns(literal("lexical").label("kind"), scores.c.raw_score)
        .order_by(scores.c.raw_score.desc(), chunk.id)
        .limit(limit)
    )
    return ready, arm
