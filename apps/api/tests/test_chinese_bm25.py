import hashlib
import math
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from uuid import NAMESPACE_DNS, uuid4, uuid5

import pytest
import test_knowledge_postgres as postgres
from app.api.knowledge_lexical import set_lexical_index
from app.knowledge import embeddings, lexical_index, retrieval
from app.knowledge.chinese_terms import ALGORITHM, frequencies
from app.knowledge.lexical_index import coverage, process_batch
from app.models.identity import Tenant
from app.models.knowledge import KnowledgeChunk, KnowledgeIndexState
from app.models.lexical import KnowledgeLexicalConfig as Config
from app.models.lexical import KnowledgeLexicalPart as Part
from app.models.lexical import KnowledgeLexicalPosting as Posting
from app.schemas.lexical import LexicalModeUpdate
from sqlalchemy import func, select
from test_knowledge_index_retrieval import create_shadow

pg_sessions = postgres.postgres_session_factory
VECTOR = [0.1] * 1536


def make_kb(db, name):
    tenant = Tenant(id=uuid4(), name=name, status="active")
    db.add(tenant)
    db.flush()
    kb = postgres._knowledge_base(tenant.id, name)
    db.add(kb)
    db.commit()
    return kb


def add_document(db, kb, name, texts):
    first = texts[0]
    document, first_chunk = postgres._ready_document(
        tenant_id=kb.tenant_id,
        knowledge_base_id=kb.id,
        filename=name,
        object_key=name,
        content=first,
    )
    document.chunk_count = len(texts)
    db.add(document)
    db.flush()
    chunks = [first_chunk]
    for idx, content in enumerate(texts[1:], 1):
        chunks.append(
            KnowledgeChunk(
                tenant_id=kb.tenant_id,
                knowledge_base_id=kb.id,
                document_id=document.id,
                index_version=1,
                chunk_index=idx,
                content=content,
                embedding=VECTOR,
                content_hash=hashlib.sha256(content.encode()).hexdigest(),
            )
        )
    for idx, chunk in enumerate(chunks):
        chunk.id = uuid5(NAMESPACE_DNS, f"supernova-test/{kb.name}/{name}/{idx}")
    db.add_all(chunks)
    db.commit()
    return document, chunks


def enable(db, kb):
    db.add(Config(tenant_id=kb.tenant_id, knowledge_base_id=kb.id, algorithm=ALGORITHM))
    db.commit()


def build(factory, *, size=48):
    for _ in range(100):
        if not process_batch(factory, size=size):
            return
    pytest.fail("Lexical index failed to converge")


def candidates(db, kb, query, *, release=None, docs=None, enabled=True, tenant=None):
    return retrieval._ranked_candidates(
        db, tenant or kb.tenant_id, kb.id, release, docs, VECTOR, query, 20, lexical_enabled=enabled
    )


def lexical(rows):
    return sorted(
        ((float(score), chunk) for chunk, _, kind, score, _ in rows if kind == "lexical"),
        key=lambda x: (-x[0], x[1].id),
    )


def test_tokenizer_preserves_identifiers_negation_units_and_currency():
    assert frequencies("请问 ＸＨ‑２００Ｓ 多少钱？") == {"xh-200s": 1, "价格": 1}
    assert frequencies("ＡＢ-01.20 AB-01.2") == {"ab-01.20": 1, "ab-01.2": 1}
    assert frequencies("￥129.00，129元") == {"人民币": 2, "129": 2}
    assert frequencies("12 V、12伏、12v，5毫米、5 mm") == {"12v": 3, "5mm": 2}
    assert frequencies("退货邮费") == frequencies("退货运费")
    assert frequencies("不支持退货") != frequencies("支持退货")
    assert frequencies("的？请问") == {}
    assert len(next(iter(frequencies("A" * 1000)))) <= 96


# Label each question with the chunk that contains its answer. Keep close product
# numbers and similar after-sales topics in the same corpus for both algorithms.
CORPUS = [
    "星河 XH-200S 建议售价 129 元。",
    "星河 XH-200 建议售价 99 元。",
    "星河 XH-210S 标准套装售价 199 元。",
    "XH-200S 官方质保期为两年，电池另行保修。",
    "退货运费由卖家承担，请保留快递单据。",
    "换货运费由买家承担，可与客服确认寄回地址。",
    "退款到帐需要三个工作日，原路退回。",
    "发货时效为付款后两个工作日。",
    "L-12 适配器输出 12V；L-24 适配器输出 24V。",
    "活动价 129.50 元的配件为 HX-05 转接头。",
]
QUESTIONS = [
    ("XH-200S 多少钱", 0),
    ("ＸＨ－２００卖价", 1),
    ("XH-210S 的价钱", 2),
    ("XH-200S 的保修期", 3),
    ("退货邮费谁付", 4),
    ("换货邮费", 5),
    ("退钱多久到账", 6),
    ("付款后多久发货", 7),
    ("12 伏适配器", 8),
    ("￥129.50 的转接头", 9),
]


def test_chinese_lexical_top1_comparison(pg_sessions):
    with pg_sessions() as db:
        kb = make_kb(db, "词法对照")
        _, chunks = add_document(db, kb, "catalog", CORPUS)
        enable(db, kb)
        build(pg_sessions, size=3)
        hits = {}
        for enabled, name in [(False, "pg_trgm"), (True, ALGORITHM)]:
            correct = []
            for query, target in QUESTIONS:
                rows = candidates(db, kb, query, enabled=enabled)
                assert {r[4] for r in rows} == {name}
                ranked = lexical(rows)
                correct.append(bool(ranked) and ranked[0][1].id == chunks[target].id)
            hits[name] = sum(correct)
            print(f"{name} lexical Top-1: {hits[name]}/{len(QUESTIONS)} {correct}")
        assert hits[ALGORITHM] >= 9 and hits[ALGORITHM] > hits["pg_trgm"]


def test_exact_bm25_scores_partial_build_scope_and_invalidation(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        kb = make_kb(db, "尺寸")
        doc, chunks = add_document(db, kb, "one", ["sku-7 sku-7", "sku-7 blue blue", "red"])
        assert not process_batch(pg_sessions)
        enable(db, kb)
        assert process_batch(pg_sessions, size=1)
        assert coverage(db, kb.tenant_id, kb.id)["indexed_chunks"] == 1
        assert {r[4] for r in candidates(db, kb, "sku-7")} == {"pg_trgm"}
        build(pg_sessions, size=1)
        ranked = lexical(candidates(db, kb, "sku-7"))
        assert [ch.id for _, ch in ranked] == [ch.id for ch in chunks[:2]]
        # N=3, df=2, average length=(2+3+1)/3=2.
        idf = math.log(1 + (3 - 2 + 0.5) / (2 + 0.5))
        assert ranked[0][0] == pytest.approx(idf * 2 * 2.2 / (2 + 1.2))
        assert ranked[1][0] == pytest.approx(idf * 2.2 / (1 + 1.2 * (0.25 + 0.75 * 3 / 2)))
        assert not lexical(candidates(db, kb, "请问？"))
        assert not lexical(candidates(db, kb, "sku-70"))
        other = make_kb(db, "另一个工作区")
        other_doc, _ = add_document(db, other, "secret", ["sku-7"])
        enable(db, other)
        build(pg_sessions)
        assert not candidates(db, kb, "sku-7", tenant=other.tenant_id)
        assert not candidates(db, kb, "sku-7", docs=[other_doc.id])
        extra, _ = add_document(db, kb, "two", ["pending"])
        assert {r[4] for r in candidates(db, kb, "sku-7")} == {"pg_trgm"}
        assert {r[4] for r in candidates(db, kb, "sku-7", docs=[doc.id])} == {ALGORITHM}
        assert [score for score, _ in lexical(candidates(db, kb, "sku-7", docs=[doc.id]))] == [
            score for score, _ in ranked
        ]

        # Even an older writer updating physical chunks in place must invalidate its terms.
        chunks[0].content = "sku-70"
        db.commit()
        assert not db.get(Part, (kb.tenant_id, kb.id, doc.id), populate_existing=True)
        build(pg_sessions)
        assert [ch.id for _, ch in lexical(candidates(db, kb, "sku-7"))] == [chunks[1].id]
        assert [ch.id for _, ch in lexical(candidates(db, kb, "sku-70"))] == [chunks[0].id]
        config = embeddings.EmbeddingConfig(
            "https://fixture.invalid", "unit", "openai", "test", 1536
        )
        monkeypatch.setattr(retrieval, "resolve_embedding_config", lambda *_: config)
        monkeypatch.setattr(
            retrieval, "embed_texts", lambda *_: embeddings.EmbeddingBatch([VECTOR], 1, True, 1)
        )
        hits = retrieval.retrieve_knowledge_base(
            db,
            tenant_id=kb.tenant_id,
            knowledge_base=kb,
            query="sku-70",
            document_ids=[doc.id],
            record_usage=False,
        )
        hit = next(h for h in hits if h["chunk_id"] == chunks[0].id)
        assert hit["metadata"]["lexical_method"] == ALGORITHM
        assert hit["metadata"]["bm25_score"] > 0 and hit["metadata"]["rrf_score"] > 0
        assert hit["lexical_rank"] == 1
        extra.status = "deleted"
        db.commit()
        assert not db.get(Part, (kb.tenant_id, kb.id, extra.id))
        db.delete(db.get(Config, (kb.tenant_id, kb.id)))
        db.commit()
        posting_count = select(func.count()).select_from(Posting)
        assert db.scalar(posting_count.where(Posting.tenant_id == kb.tenant_id)) == 0
        assert db.scalar(posting_count.where(Posting.tenant_id == other.tenant_id)) == 1


def test_failed_batch_can_retry_without_duplicate_postings(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        kb = make_kb(db, "失败重试")
        doc, chunks = add_document(db, kb, "document", ["first", "second", "third"])
        enable(db, kb)
        assert process_batch(pg_sessions, size=1)

        def fail_on_third(text):
            if text == "third":
                raise ValueError("synthetic tokenizer failure")
            return frequencies(text)

        with monkeypatch.context() as patch:
            patch.setattr(lexical_index, "frequencies", fail_on_third)
            assert process_batch(pg_sessions, size=2)
        state = coverage(db, kb.tenant_id, kb.id)
        assert state["failed_documents"] == 1 and state["indexed_chunks"] == 1
        assert not process_batch(pg_sessions)
        assert {r[4] for r in candidates(db, kb, "first")} == {"pg_trgm"}
        owner = SimpleNamespace(
            tenant=SimpleNamespace(id=kb.tenant_id), membership=SimpleNamespace(role="owner")
        )
        result = set_lexical_index(kb.id, LexicalModeUpdate(algorithm=ALGORITHM), owner, db)
        assert result.status == "building" and result.indexed_chunks == 0

        start = Barrier(2)

        def run_worker():
            start.wait(timeout=10)
            return process_batch(pg_sessions, size=1)

        with ThreadPoolExecutor(max_workers=2) as workers:
            tasks = [workers.submit(run_worker) for _ in range(2)]
            assert any([task.result(timeout=15) for task in tasks])
        build(pg_sessions, size=1)
        part = db.get(Part, (kb.tenant_id, kb.id, doc.id), populate_existing=True)
        assert part.status == "ready" and part.indexed_chunks == part.total_length == len(chunks)
        for chunk in chunks:
            assert [c.id for _, c in lexical(candidates(db, kb, chunk.content))] == [chunk.id]


def test_publish_and_rollback_use_only_active_terms_and_original_ids(pg_sessions):
    with pg_sessions() as db:
        kb = make_kb(db, "发布恢复")
        doc, legacy = add_document(db, kb, "original", ["original-code"])
        enable(db, kb)
        build(pg_sessions)
        profile = {"source": "byok", "model_name": "test"}
        release, shadow = create_shadow(db, kb, doc, profile, 1)
        shadow.content = "active-code"
        db.commit()
        assert not lexical(candidates(db, kb, "active-code"))
        state = KnowledgeIndexState(
            tenant_id=kb.tenant_id,
            knowledge_base_id=kb.id,
            active_release_id=release.id,
            last_revision=1,
            generation=1,
        )
        db.add(state)
        db.commit()
        assert {r[4] for r in candidates(db, kb, "active-code", release=release.id)} == {"pg_trgm"}
        build(pg_sessions)
        assert [
            ch.id for _, ch in lexical(candidates(db, kb, "active-code", release=release.id))
        ] == [shadow.id]
        assert not lexical(candidates(db, kb, "original-code", release=release.id))
        state.active_release_id = None
        db.commit()
        assert {r[4] for r in candidates(db, kb, "original-code")} == {"pg_trgm"}
        build(pg_sessions)
        assert [ch.id for _, ch in lexical(candidates(db, kb, "original-code"))] == [legacy[0].id]
