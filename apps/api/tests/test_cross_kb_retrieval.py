import math
from uuid import UUID, uuid4

import pytest
import test_knowledge_postgres as postgres
from app.knowledge import embeddings, retrieval
from app.knowledge.observations import observe_embedding_attempt
from app.models.catalog import ModelProvider, Persona, PersonaKnowledgeBase
from app.models.identity import Tenant
from app.models.knowledge import (
    KnowledgeIndexObservation,
    KnowledgeIndexState,
    KnowledgeUsageRecord,
)
from sqlalchemy import delete, func, select
from test_chinese_bm25 import add_document, build, enable
from test_knowledge_index_retrieval import create_shadow

pg_sessions = postgres.postgres_session_factory


def vector(index=0, strength=1.0):
    result = [0.0] * 1536
    result[index] = strength
    result[-1] = math.sqrt(1 - strength**2)
    return result


def workspace(db, monkeypatch):
    tenant = Tenant(id=uuid4(), name="知识检索", status="active")
    db.add(tenant)
    db.flush()
    persona = Persona(
        id=uuid4(),
        tenant_id=tenant.id,
        name="售后",
        slug="support",
        description="",
        system_prompt="根据资料回答",
        model_source="byok",
        model_name="chat",
        temperature=0.3,
        top_p=0.9,
        max_tokens=128,
        enabled=True,
    )
    db.add(persona)
    db.commit()
    monkeypatch.setattr(embeddings, "validate_public_service_url", lambda _: None)
    monkeypatch.setattr(embeddings, "decrypt_provider_api_key", lambda value: value)
    return tenant, persona


def provider(db, tenant, name):
    model = ModelProvider(
        id=uuid4(),
        tenant_id=tenant.id,
        name=name,
        enabled=True,
        provider_type="openai_compatible",
        base_url="https://fixture.invalid/v1",
        api_key_ciphertext="fixture-" + name,
    )
    db.add(model)
    db.commit()
    return model


def add_kb(db, tenant, persona, model, name, *, top_k=5, kb_id=None):
    kb = postgres._knowledge_base(tenant.id, name)
    kb.id = kb_id or kb.id
    kb.retrieval_top_k = top_k
    kb.embedding_source = "byok"
    kb.embedding_provider_id = model.id
    kb.embedding_model_name = "fixture-1536"
    db.add(kb)
    db.flush()
    if persona is not None:
        db.add(
            PersonaKnowledgeBase(
                tenant_id=tenant.id, persona_id=persona.id, knowledge_base_id=kb.id
            )
        )
    db.commit()
    return kb


def provider_stub(monkeypatch, lookup=None, during=None):
    calls = []

    def embed(config, texts):
        calls.append((config.model_name, config.api_key, texts[0]))
        with observe_embedding_attempt(config.model_name) as observation:
            observation.input_tokens = 7
            if during:
                during(len(calls))
        return embeddings.EmbeddingBatch([lookup(texts[0]) if lookup else vector()], 7, True, 1)

    monkeypatch.setattr(retrieval, "embed_texts", embed)
    return calls


CASES = [
    ("AX-10 标准版多少钱", "AX-10 标准版建议售价为 129 元。", "AX-10 专业版建议售价为 259 元。", 0),
    ("BX-20 专业版保修期", "BX-20 标准版保修一年。", "BX-20 专业版质保期为三年。", 1),
    (
        "CX-30 标准版退货邮费谁付",
        "CX-30 标准版退货运费由卖家承担。",
        "CX-30 专业版退货运费由买家承担。",
        0,
    ),
    (
        "DX-40 专业版适配器输出电压",
        "DX-40 标准版适配器输出 12V。",
        "DX-40 专业版适配器输出 24V。",
        1,
    ),
    (
        "EX-50 标准版发货时效",
        "EX-50 标准版付款后两个工作日内发货。",
        "EX-50 专业版付款后五个工作日内发货。",
        0,
    ),
    ("FX-60 专业版换货期限", "FX-60 标准版换货期限为七天。", "FX-60 专业版换货期限为十五天。", 1),
]


def test_labelled_cross_kb_ranking_and_query_reuse(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        tenant, persona = workspace(db, monkeypatch)
        model = provider(db, tenant, "shared")
        books = []
        gold = {}
        for edition, name in enumerate(["基础版手册", "专业版手册"]):
            kb = add_kb(db, tenant, persona, model, name, top_k=3)
            _, chunks = add_document(db, kb, name + "-目录", [case[1 + edition] for case in CASES])
            for i, ((question, _, _, target), chunk) in enumerate(zip(CASES, chunks, strict=True)):
                chunk.embedding = vector(i, 1 if edition == target else 0.7)
                if edition == target:
                    gold[question] = chunk.id
            db.commit()
            enable(db, kb)
            books.append(kb)
        build(pg_sessions)
        calls = provider_stub(monkeypatch, lambda q: vector([r[0] for r in CASES].index(q)))
        correct_before = correct_after = 0
        before_calls = after_calls = 0
        for question, expected in gold.items():
            before = len(calls)
            # Reproduce the pre-change reader: order KBs by creation time, fuse locally,
            # then stable-sort their unmodified local RRF values.
            old = []
            for book in books:
                old.extend(
                    retrieval.retrieve_knowledge_base(
                        db,
                        tenant_id=tenant.id,
                        knowledge_base=book,
                        query=question,
                        record_usage=False,
                        persona_id=persona.id,
                    )
                )
            old.sort(key=lambda h: h["rrf_score"], reverse=True)
            correct_before += old[0]["chunk_id"] == expected
            before_calls += len(calls) - before
            before = len(calls)
            context, citations = retrieval.retrieve_persona_context(
                db, tenant_id=tenant.id, persona_id=persona.id, query=question
            )
            correct_after += citations[0]["chunk_id"] == str(expected)
            after_calls += len(calls) - before
            assert len(citations) <= 3 and citations[0]["snippet"] in context
            assert citations[0]["ranking_mode"] == "cross_kb_rrf"
            assert citations[0]["vector_rank"] == citations[0]["lexical_rank"] == 1
        print(
            f"Paired Top-1: {correct_before}/{len(CASES)} -> {correct_after}/{len(CASES)}; "
            f"query embeddings: {before_calls} -> {after_calls}"
        )
        assert correct_after == len(CASES) and correct_after > correct_before
        assert (before_calls, after_calls) == (12, 6)
        rows = db.execute(
            select(
                KnowledgeUsageRecord.operation,
                func.count(),
                func.sum(KnowledgeUsageRecord.input_tokens),
                func.sum(KnowledgeUsageRecord.request_count),
            ).group_by(KnowledgeUsageRecord.operation)
        ).all()
        assert set(rows) == {("query_embedding", 6, 42, 6), ("retrieval", 12, 0, 0)}


def test_pooled_bm25_uses_only_authorized_active_corpus(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        tenant, persona = workspace(db, monkeypatch)
        model = provider(db, tenant, "query")
        first = add_kb(db, tenant, persona, model, "甲库")
        _, a = add_document(db, first, "a", ["needle", "spare bag"])
        second = add_kb(db, tenant, persona, model, "乙库")
        doc, _ = add_document(db, second, "b", ["unpublished needle needle"])
        profile = embeddings.freeze_embedding_profile(db, second)
        release, active = create_shadow(db, second, doc, profile, 1)
        active.content = "needle needle"
        db.add(
            KnowledgeIndexState(
                tenant_id=tenant.id,
                knowledge_base_id=second.id,
                active_release_id=release.id,
                last_revision=1,
                generation=1,
            )
        )
        db.commit()
        secret = add_kb(db, tenant, None, model, "未绑定库")
        add_document(db, secret, "excluded", ["needle"] * 15)
        other_tenant, other_persona = workspace(db, monkeypatch)
        foreign = add_kb(
            db, other_tenant, other_persona, provider(db, other_tenant, "foreign"), "其他租户"
        )
        add_document(db, foreign, "foreign", ["needle"] * 15)
        for kb in (first, second, secret, foreign):
            enable(db, kb)
        build(pg_sessions)
        calls = provider_stub(monkeypatch)
        _, hits = retrieval.retrieve_persona_context(
            db, tenant_id=tenant.id, persona_id=persona.id, query="needle"
        )
        by_id = {h["chunk_id"]: h for h in hits}
        assert set(by_id) <= {str(c.id) for c in [*a, active]}
        assert len(calls) == 1  # legacy and published views share the authorized credential domain
        # N=3, df=2, total length=1+2+2. Hidden chunks and the inactive v1 do not contribute.
        idf = math.log1p((3 - 2 + 0.5) / (2 + 0.5))
        for chunk, tf, dl in [(a[0], 1, 1), (active, 2, 2)]:
            expected = idf * tf * 2.2 / (tf + 1.2 * (0.25 + 0.75 * dl / (5 / 3)))
            assert by_id[str(chunk.id)]["bm25_score"] == pytest.approx(expected, abs=1e-6)
        assert by_id[str(active.id)]["lexical_rank"] == 1
        assert db.scalar(select(func.count()).select_from(KnowledgeIndexObservation)) == 1


def test_incompatible_credentials_have_independent_calls_and_fair_quotas(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        tenant, persona = workspace(db, monkeypatch)
        first = add_kb(
            db, tenant, persona, provider(db, tenant, "key-a"), "A", top_k=2, kb_id=UUID(int=1)
        )
        second = add_kb(
            db, tenant, persona, provider(db, tenant, "key-b"), "B", top_k=4, kb_id=UUID(int=2)
        )
        for kb in (first, second):
            add_document(
                db, kb, kb.name, ["needle high", "needle medium", "needle low", "needle echo"]
            )
        calls = provider_stub(monkeypatch)
        for _ in range(2):
            _, hits = retrieval.retrieve_persona_context(
                db, tenant_id=tenant.id, persona_id=persona.id, query="needle"
            )
            assert [h["ranking_group"] for h in hits] == [1, 2, 1, 2]
            assert [h["group_rank"] for h in hits] == [1, 1, 2, 2]
            assert {h["ranking_mode"] for h in hits} == {"cross_kb_interleaved"}
            assert "fixture-key" not in str(hits)
        assert [c[1] for c in calls] == ["fixture-key-a", "fixture-key-b"] * 2
        # Even identical credential bytes do not merge two separate provider authorizations.
        db.get(ModelProvider, second.embedding_provider_id).api_key_ciphertext = "fixture-key-a"
        db.commit()
        calls.clear()
        _, hits = retrieval.retrieve_persona_context(
            db, tenant_id=tenant.id, persona_id=persona.id, query="needle"
        )
        assert len(calls) == 2 and {h["ranking_group"] for h in hits} == {1, 2}


def test_revoked_kb_excluded_from_pooled_statistics_and_cached_vector(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        tenant, persona = workspace(db, monkeypatch)
        model = provider(db, tenant, "common")
        a = add_kb(db, tenant, persona, model, "删除绑定", kb_id=UUID(int=1))
        b = add_kb(db, tenant, persona, model, "保留绑定", kb_id=UUID(int=2))
        add_document(db, a, "a", ["needle secret"] * 12)
        _, keep = add_document(db, b, "b", ["needle"])
        for kb in (a, b):
            enable(db, kb)
        build(pg_sessions)

        def revoke(_):
            with pg_sessions.begin() as other:
                other.execute(
                    delete(PersonaKnowledgeBase).where(
                        PersonaKnowledgeBase.knowledge_base_id == a.id
                    )
                )

        calls = provider_stub(monkeypatch, during=revoke)
        ctx, hits = retrieval.retrieve_persona_context(
            db, tenant_id=tenant.id, persona_id=persona.id, query="needle"
        )
        assert [h["chunk_id"] for h in hits] == [str(keep[0].id)]
        assert "secret" not in ctx and len(calls) == 1
        assert hits[0]["bm25_score"] == pytest.approx(math.log1p(0.5 / 1.5), abs=1e-6)


def test_revocation_during_ranking_recomputes_the_corpus(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        tenant, persona = workspace(db, monkeypatch)
        model = provider(db, tenant, "shared")
        first = add_kb(db, tenant, persona, model, "撤销库", kb_id=UUID(int=1))
        second = add_kb(db, tenant, persona, model, "保留库", kb_id=UUID(int=2))
        add_document(db, first, "obsolete", ["needle secret"] * 8)
        _, good = add_document(db, second, "current", ["needle"])
        for kb in (first, second):
            enable(db, kb)
        build(pg_sessions)
        calls = provider_stub(monkeypatch)
        original = retrieval._rank_snapshot
        snapshots = []

        def revoke_before_delivery(*args):
            result = original(*args)
            snapshots.append(True)
            if len(snapshots) == 1:
                with pg_sessions.begin() as writer:
                    writer.execute(
                        delete(PersonaKnowledgeBase).where(
                            PersonaKnowledgeBase.knowledge_base_id == first.id
                        )
                    )
            return result

        monkeypatch.setattr(retrieval, "_rank_snapshot", revoke_before_delivery)
        ctx, hits = retrieval.retrieve_persona_context(
            db, tenant_id=tenant.id, persona_id=persona.id, query="needle"
        )
        assert len(snapshots) == 2 and len(calls) == 1
        assert [h["chunk_id"] for h in hits] == [str(good[0].id)]
        assert "secret" not in ctx
        assert hits[0]["bm25_score"] == pytest.approx(math.log1p(0.5 / 1.5), abs=1e-6)
        logical = db.scalars(
            select(KnowledgeUsageRecord).where(KnowledgeUsageRecord.operation == "retrieval")
        ).all()
        assert [(r.knowledge_base_id, r.chunk_count) for r in logical] == [(second.id, 1)]


def test_mixed_lexical_readiness_and_per_kb_threshold(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        tenant, persona = workspace(db, monkeypatch)
        model = provider(db, tenant, "mixed")
        ready = add_kb(db, tenant, persona, model, "就绪库")
        lagging = add_kb(db, tenant, persona, model, "待建库")
        _, (a,) = add_document(db, ready, "ready", ["needle"])
        enable(db, ready)
        build(pg_sessions)
        _, (b, low) = add_document(db, lagging, "lagging", ["needle", "unrelated"])
        low.embedding = vector(1)
        lagging.retrieval_score_threshold = 0.8
        db.commit()
        enable(db, lagging)
        calls = provider_stub(monkeypatch)
        _, hits = retrieval.retrieve_persona_context(
            db, tenant_id=tenant.id, persona_id=persona.id, query="needle"
        )
        methods = {h["chunk_id"]: h["lexical_method"] for h in hits}
        assert methods == {str(a.id): "bm25_zh_v1", str(b.id): "pg_trgm"}
        first = next(h for h in hits if h["chunk_id"] == str(a.id))
        assert first["bm25_score"] == pytest.approx(math.log1p(0.5 / 1.5), abs=1e-6)
        assert len(calls) == 1
        build(pg_sessions)
        _, hits = retrieval.retrieve_persona_context(
            db, tenant_id=tenant.id, persona_id=persona.id, query="needle"
        )
        assert {h["lexical_method"] for h in hits} == {"bm25_zh_v1"}


def test_publication_and_credential_change_during_inference(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        tenant, persona = workspace(db, monkeypatch)
        model = provider(db, tenant, "before")
        a = add_kb(db, tenant, persona, model, "公开索引", kb_id=UUID(int=2))
        doc, _ = add_document(db, a, "a", ["previous"])
        b = add_kb(db, tenant, persona, model, "等待资料", kb_id=UUID(int=1))
        add_document(db, b, "b", ["other"])
        release, shadow = create_shadow(db, a, doc, embeddings.freeze_embedding_profile(db, a), 1)
        shadow.content = "published needle"
        db.commit()

        def switch(call_number):
            if call_number == 1:
                with pg_sessions.begin() as other:
                    other.get(ModelProvider, model.id).api_key_ciphertext = "fixture-rotated"
                    other.add(
                        KnowledgeIndexState(
                            tenant_id=tenant.id,
                            knowledge_base_id=a.id,
                            active_release_id=release.id,
                            last_revision=1,
                            generation=1,
                        )
                    )

        calls = provider_stub(monkeypatch, during=switch)
        ctx, hits = retrieval.retrieve_persona_context(
            db, tenant_id=tenant.id, persona_id=persona.id, query="needle"
        )
        assert [c[1] for c in calls] == ["fixture-before", "fixture-rotated"]
        assert "published needle" in ctx and "previous" not in ctx
        assert str(shadow.id) in {h["chunk_id"] for h in hits}
        assert {h["ranking_group"] for h in hits} == {1}
