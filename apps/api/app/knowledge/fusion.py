"""Fuse comparable candidates, then interleave independent embedding spaces."""

from collections import Counter, defaultdict
from itertools import groupby, islice, zip_longest
from operator import itemgetter

RRF_K = 60


def _channel_ranks(hits, score_field, rank_field):
    """Equal scores receive the same competition rank, independent of KB or UUID order."""
    ranked = sorted(
        (h for h in hits if h[score_field] is not None), key=itemgetter(score_field), reverse=True
    )
    position = 1
    for _, tied in groupby(ranked, key=itemgetter(score_field)):
        rank = position
        for hit in tied:
            hit[rank_field] = rank
            hit["rrf_score"] += 1.0 / (RRF_K + rank)
            position += 1


def include_fallback(wider, fallback, limit):
    """Reserve slots for existing citations so final per-KB caps can still be filled."""
    required = {hit["chunk_id"] for hit in fallback}
    extra_slots = limit - len(required)
    selected = []
    for hit in wider:
        if hit["chunk_id"] not in required:
            if not extra_slots:
                continue
            extra_slots -= 1
        selected.append(hit)
    present = {hit["chunk_id"] for hit in selected}
    selected.extend(hit for hit in fallback if hit["chunk_id"] not in present)
    return selected


def fuse_spaces(pools, limits):
    """Each pool contains only hits from one authorized model and credential domain."""
    groups = []
    for hits in pools:
        if not hits:
            continue
        methods = defaultdict(list)
        for hit in hits:
            hit["vector_rank"] = hit["lexical_rank"] = None
            hit["rrf_score"] = 0.0
            methods[hit["lexical_method"]].append(hit)
        _channel_ranks(hits, "vector_score", "vector_rank")
        # Trigram similarity and BM25 have different scales. BM25 scores within this
        # method share one corpus across its ready KBs; other methods get their own ranks.
        for candidates in methods.values():
            _channel_ranks(candidates, "lexical_score", "lexical_rank")
        hits.sort(
            key=lambda h: (
                -h["rrf_score"],
                h["vector_rank"] or float("inf"),
                h["lexical_rank"] or float("inf"),
                h["chunk_id"],
            )
        )
        used = Counter()
        retained = []
        for hit in hits:
            kb = hit["knowledge_base_id"]
            if used[kb] < limits[kb]:
                retained.append(hit)
                used[kb] += 1
        groups.append(retained)

    if not groups:
        return []
    # A group with lexical evidence goes first; stable KB IDs resolve ties between
    # incomparable spaces. Each nonempty group gets one turn per round.
    groups.sort(
        key=lambda group: (
            not any(h["lexical_rank"] for h in group),
            min(h["knowledge_base_id"] for h in group),
        )
    )
    mode = "cross_kb_rrf" if len(groups) == 1 else "cross_kb_interleaved"
    for index, group in enumerate(groups, 1):
        for group_rank, hit in enumerate(group, 1):
            hit["ranking_mode"] = mode
            hit["ranking_group"] = index
            hit["group_rank"] = group_rank
    ordered = (hit for row in zip_longest(*groups) for hit in row if hit is not None)
    return list(islice(ordered, max(limits.values())))
