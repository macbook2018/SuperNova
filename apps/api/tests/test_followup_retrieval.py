from types import SimpleNamespace

import pytest
from app.knowledge import followup, retrieval
from app.models.catalog import PersonaKnowledgeBase
from app.models.knowledge import KnowledgeUsageRecord
from app.schemas.gateway import ChatMessage
from sqlalchemy import delete, func, select, text
from test_chinese_bm25 import add_document
from test_cross_kb_retrieval import add_kb, provider, provider_stub, vector, workspace
from test_knowledge_postgres import postgres_session_factory

pg_sessions = postgres_session_factory
POLICY = SimpleNamespace(knowledge_query_history_tokens=512, knowledge_query_timeout_ms=400)
PREVIOUS = "专业版能退货吗？"
QUESTION = "那运费呢？"
RAW = "那运费呢？标准版运费由买家承担。"
GOLD = "专业版退货邮费由商家承担。"


def user(content, name=None):
    return ChatMessage(role="user", content=content, name=name)


def plan(*history, persona=POLICY, **kwargs):
    return followup.plan_followup(persona, list(history), **kwargs)


def test_request_local_questions_preserve_numbers_dates_negation_and_ignore_assistant():
    previous = "AX-120 专业版在 2025-08-01 之后未拆封，满 99.50 元，不能退款吗？"
    history = [
        user(previous),
        ChatMessage(role="assistant", content="其他商品 AB-4"),
        user("多久到账？"),
    ]
    found = plan(*history)
    assert found.query == previous + "\n多久到账？" and found.history_turns == 1
    assert "ax-120" in found.subjects and "专业版" in found.subjects
    two = plan(*history, user(QUESTION))
    assert two.history_turns == 2 and two.query == found.query + "\n" + QUESTION
    for new_topic in (
        "那 AX-30 的运费呢？",
        "基础版保修期是多久？",
        "另外想问发票",
        "运费超过 20 元吗？",
    ):
        assert plan(*history, user(new_topic)).status == "standalone"
    assert "query" not in found.summary() and "AX-120" not in str(found.summary())
    assert plan(user(QUESTION)).status == "no_history"
    assert plan(user("Can I return my AX-1?"), user("What about shipping costs?")).query
    assert "路由器" in plan(user("请问路由器专业版能退货吗？"), user(QUESTION)).subjects


def test_boundaries_and_whole_turn_budget():
    assert plan(user(PREVIOUS, "a"), user(QUESTION, "b")).status == "history_boundary"
    assert (
        plan(user(PREVIOUS), user(QUESTION), group=True, sender="buyer").status
        == "history_boundary"
    )
    assert plan(user(PREVIOUS, "buyer"), user(QUESTION), group=True, sender="buyer").query
    assert not plan(
        user(PREVIOUS, "buyer"), user(QUESTION, "different"), group=True, sender="buyer"
    ).query
    assert not plan(
        user(PREVIOUS), ChatMessage(role="system", content="开始其他会话"), user(QUESTION)
    ).query
    assert not plan(
        user(PREVIOUS),
        user([{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]),
        user(QUESTION),
    ).query
    assert not plan(
        user(PREVIOUS), *[ChatMessage(role="assistant", content="应答")] * 8, user(QUESTION)
    ).query
    assert plan(user("请问 " + "专业版" * 400), user(QUESTION)).status == "budget_exceeded"
    assert plan(user(PREVIOUS), *[user("要多久？")] * 3, user(QUESTION)).status == "budget_exceeded"
    assert plan(user("你好"), user(QUESTION)).status == "no_subject"


def setup_case(db, monkeypatch, *, top_k=2):
    tenant, persona = workspace(db, monkeypatch)
    persona.knowledge_query_mode = followup.MODE
    persona.knowledge_query_timeout_ms = 1000
    model = provider(db, tenant, "model")
    kb = add_kb(db, tenant, persona, model, "售后手册", top_k=top_k)
    _, generic = add_document(db, kb, "标准手册", [RAW])
    _, specific = add_document(db, kb, "专业手册", [GOLD])
    generic[0].embedding, specific[0].embedding = vector(), vector(1)
    db.commit()
    params = dict(tenant_id=tenant.id, persona_id=persona.id, query=QUESTION)
    calls = provider_stub(monkeypatch)
    return tenant, persona, kb, params, calls


def test_real_pg_two_lanes_and_accounting(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        tenant, persona, kb, params, calls = setup_case(db, monkeypatch)
        _, original = retrieval.retrieve_persona_context(db, **params)
        assert original[0]["snippet"] == RAW
        hidden = add_kb(db, tenant, None, provider(db, tenant, "hidden"), "隐藏业务")
        add_document(db, hidden, "专业版", ["专业版退货邮费为 999 元。"])
        other, outsider = workspace(db, monkeypatch)
        private = add_kb(db, other, outsider, provider(db, other, "other"), "外部")
        add_document(db, private, "外部专业版", ["专业版退货运费为 888 元。"])
        active = plan(user(PREVIOUS), user(QUESTION), persona=persona)
        ctx, cited = retrieval.retrieve_persona_context(db, **params, followup=active)
        assert [c["snippet"] for c in cited] == [GOLD, RAW], (active, cited)
        assert active.status == "applied" and active.candidate_count == 1
        assert cited[0]["followup_query_rank"] == 1 and cited[1]["original_query_rank"] == 1
        assert len({h["chunk_id"] for h in cited}) == len(cited)
        assert "888" not in ctx and "999" not in ctx
        assert [c[-1] for c in calls] == [QUESTION, QUESTION]
        count = db.scalar(
            select(func.count())
            .select_from(KnowledgeUsageRecord)
            .where(
                KnowledgeUsageRecord.knowledge_base_id == kb.id,
                KnowledgeUsageRecord.operation == "retrieval",
            )
        )
        assert count == 2


def test_combined_manual_and_amount_do_not_promote_wrong_edition_or_amount(
    pg_sessions, monkeypatch
):
    with pg_sessions() as db:
        _, persona, kb, params, _ = setup_case(db, monkeypatch)
        kb.retrieval_score_threshold = 0
        _, chunks = add_document(
            db,
            kb,
            "专业版与标准版手册",
            [
                "标准版退货运费为 99.50 元。",
                "专业版退货运费为 199.50 元。",
                "专业版 99.50元优惠商品免运费。",
            ],
        )
        chunks[0].metadata_json = {"index_prefix": "专业版与标准版手册"}
        db.commit()
        active = plan(user("专业版 99.50 元的商品能退货吗？"), user(QUESTION), persona=persona)
        _, cited = retrieval.retrieve_persona_context(db, **params, followup=active)
        assert active.candidate_count == 1 and cited[0]["chunk_id"] == str(chunks[2].id)


def test_followup_full_source_text_and_refund_observations(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        _, persona, kb, params, calls = setup_case(db, monkeypatch)
        kb.retrieval_score_threshold = 0.15
        _, rows = add_document(
            db, kb, "退款政策", ["多久到账？月付套餐退款当天到账。", "年付套餐退款七个工作日到账。"]
        )
        rows[0].embedding, rows[1].embedding = vector(), vector(1)
        db.commit()
        query = "多久到账？"
        active = plan(user("年付套餐怎么退款？"), user(query), persona=persona)
        _, cited = retrieval.retrieve_persona_context(
            db, **{**params, "query": query}, followup=active
        )
        assert active.status == "applied" and cited[0]["chunk_id"] == str(rows[1].id)
        assert [c[-1] for c in calls] == [query]


@pytest.mark.parametrize("step", ["_followup_rows", "_check_followup"])
def test_optional_database_timeout_restores_policy_and_original_results(
    pg_sessions, monkeypatch, step
):
    with pg_sessions() as db:
        _, persona, _, params, calls = setup_case(db, monkeypatch)
        persona.knowledge_query_timeout_ms = 60
        db.commit()
        db.execute(text("SET statement_timeout = '3s'"))
        db.commit()
        _, raw = retrieval.retrieve_persona_context(db, **params)

        def slow(session, *_args):
            session.execute(text("SELECT pg_sleep(0.18)"))
            return []

        monkeypatch.setattr(retrieval, step, slow)
        active = plan(user(PREVIOUS), user(QUESTION), persona=persona)
        _, fallback = retrieval.retrieve_persona_context(db, **params, followup=active)
        assert active.status == "timeout" and fallback == raw
        assert db.scalar(text("SHOW statement_timeout")) == "3s"
        assert len(calls) == 2


@pytest.mark.parametrize("change", ["mode", "budget", "unbind", "delete"])
def test_supplement_rechecks_snapshot_before_use(pg_sessions, monkeypatch, change):
    with pg_sessions() as db:
        tenant, persona, kb, params, _ = setup_case(db, monkeypatch, top_k=1)
        # Modify the policy/source after local SQL but before the final read lock.
        original = retrieval._local_followup
        actions = []

        def modify(*args):
            got = original(*args)
            if not actions:
                assert got
                actions.append(True)
                with pg_sessions.begin() as writer:
                    if change == "mode":
                        writer.get(type(persona), persona.id).knowledge_query_mode = "latest_only"
                    elif change == "budget":
                        writer.get(type(persona), persona.id).knowledge_query_history_tokens += 1
                    elif change == "unbind":
                        writer.execute(
                            delete(PersonaKnowledgeBase).where(
                                PersonaKnowledgeBase.tenant_id == tenant.id,
                                PersonaKnowledgeBase.knowledge_base_id == kb.id,
                            )
                        )
                    else:
                        writer.get(
                            retrieval.KnowledgeDocument, got[0]["document_id"]
                        ).status = "deleted"
            return got

        monkeypatch.setattr(retrieval, "_local_followup", modify)
        active = plan(user(PREVIOUS), user(QUESTION), persona=persona)
        ctx, cited = retrieval.retrieve_persona_context(db, **params, followup=active)
        assert GOLD not in ctx and all("followup_query_rank" not in c for c in cited)
        if change in {"mode", "budget"}:
            assert active.status == "policy_changed" and cited[0]["snippet"] == RAW
        if change == "unbind":
            assert cited == []


def test_optional_lane_needs_literal_product_and_current_intent(pg_sessions, monkeypatch):
    with pg_sessions() as db:
        tenant, persona, kb, params, _ = setup_case(db, monkeypatch)
        _, chunks = add_document(
            db,
            kb,
            "产品政策",
            [
                "AX-10 退货运费全免。",
                "AX-1-Pro 邮费 10 元。",
                "AX-1 只有售后电话。",
                "AX-1 退货邮费为 7 元。",
            ],
        )
        kb.retrieval_score_threshold = 0
        db.commit()
        active = plan(user("AX-1 能退货吗？"), user(QUESTION), persona=persona)
        _, cited = retrieval.retrieve_persona_context(db, **params, followup=active)
        assert active.candidate_count == 1 and cited[0]["chunk_id"] == str(chunks[3].id)
