import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from app.api import knowledge_rerank as api
from app.knowledge import rerank, retrieval
from app.models.catalog import ModelProvider, PersonaKnowledgeBase
from app.models.knowledge import KnowledgeChunk, KnowledgeDocument, KnowledgeUsageRecord
from app.models.rerank import PersonaRerankConfig, RerankAttempt
from fastapi import HTTPException
from sqlalchemy import delete, func, select
from test_chinese_bm25 import add_document
from test_cross_kb_retrieval import add_kb, provider, provider_stub, vector, workspace
from test_knowledge_postgres import postgres_session_factory

pg_sessions = postgres_session_factory


@pytest.fixture
def server():
    state = SimpleNamespace(mode="ok", calls=[], during=None)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            state.calls.append((self.path, self.headers.get("Authorization"), payload))
            if state.during:
                state.during()
            if state.mode == "slow":
                time.sleep(1)
            if state.mode in {401, 403, 429, 503}:
                self.send_error(state.mode)
                return
            docs = payload["documents"]
            rows = [
                {"index": i, "relevance_score": 0.99 if s.startswith("正确") else 0.1}
                for i, s in enumerate(docs)
            ]
            if state.mode == "duplicate":
                rows[-1]["index"] = rows[0]["index"]
            result = {"results": rows[::-1]}
            if state.mode != "unknown":
                result["meta"] = {"tokens": {"input_tokens": 19, "output_tokens": 0}}
            raw = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

    http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=http.serve_forever, daemon=True)
    thread.start()
    state.base = f"http://127.0.0.1:{http.server_port}/v1"
    yield state
    http.shutdown()
    http.server_close()
    thread.join()


def principal(tenant, role="owner"):
    return SimpleNamespace(tenant=tenant, membership=SimpleNamespace(role=role))


def setup(db, monkeypatch, server, *, n=8, top=2):
    tenant, persona = workspace(db, monkeypatch)
    first = provider(db, tenant, "embedding")
    ranker = provider(db, tenant, "rerank")
    ranker.base_url = server.base
    db.commit()
    monkeypatch.setattr(rerank, "decrypt_provider_api_key", lambda text: text)
    kb = add_kb(db, tenant, persona, first, "资料甲", top_k=top)
    docs = ["正常条目 " + str(i) for i in range(n - 1)] + ["正确条目：专业版支持三年保修"]
    document, chunks = add_document(db, kb, "手册", docs)
    for i, chunk in enumerate(chunks):
        chunk.embedding = vector(0, 0.99 - i * 0.025)
    db.commit()
    provider_stub(monkeypatch)
    policy = api.Policy(
        source="byok",
        provider_id=ranker.id,
        model="fixture-rerank",
        endpoint=server.base + "/rerank",
        timeout_ms=1500,
        knowledge_base_ids=[kb.id],
    )
    return tenant, persona, kb, document, policy


def search(db, tenant, persona):
    return retrieval.retrieve_persona_context(
        db, tenant_id=tenant.id, persona_id=persona.id, query="客户咨询售后"
    )


def test_single_pool_promotes_beyond_top_k_and_accounts_once(pg_sessions, monkeypatch, server):
    with pg_sessions() as db:
        tenant, p, kb, _, policy = setup(db, monkeypatch, server, n=24, top=2)
        # Make the intended answer rank eighth, inside the 20 sent but outside the 2 cited.
        gold = db.scalar(select(KnowledgeChunk).where(KnowledgeChunk.content.startswith("正确")))
        gold.embedding = vector(0, 0.826)
        db.commit()
        _, off = search(db, tenant, p)
        assert len(off) == 2 and all("rerank_status" not in x for x in off) and not server.calls
        api.save_policy(p.id, policy, principal(tenant), db)
        ctx, on = search(db, tenant, p)
        assert on[0]["chunk_id"] == str(gold.id) and 2 < on[0]["retrieval_rank"] <= 20
        assert on[0]["rerank_status"] == "succeeded" and on[0]["snippet"] in ctx and len(on) == 2
        assert len(server.calls) == 1
        path, auth, payload = server.calls[0]
        assert (path, auth) == ("/v1/rerank", "Bearer fixture-rerank")
        assert set(payload) == {"model", "query", "documents", "top_n", "return_documents"}
        assert (
            payload["return_documents"] is False
            and len(payload["documents"]) == payload["top_n"] == 20
        )
        assert payload["model"] == policy.model
        attempt = db.scalars(select(RerankAttempt)).one()
        assert (attempt.candidate_count, attempt.input_tokens, attempt.output_tokens) == (20, 19, 0)
        assert db.scalar(select(func.sum(KnowledgeUsageRecord.input_tokens))) == 14
        assert all(payload["query"] not in str(x) for x in attempt.__dict__.values())
        api.disable_policy(p.id, principal(tenant), db)
        assert search(db, tenant, p)[1] == off and len(server.calls) == 1


def test_wider_candidate_pool_keeps_enough_sources_to_fill_final_quotas():
    from app.knowledge.fusion import include_fallback

    wider = [{"chunk_id": i, "knowledge_base_id": 1} for i in range(20)]
    other = [{"chunk_id": i, "knowledge_base_id": 2} for i in range(35, 39)]
    pool = include_fallback(wider, [wider[0], *other], 20)
    assert len({h["chunk_id"] for h in pool}) == len(pool) == 20
    selected = retrieval._select_reranked(pool, [0.5] * len(pool), {1: 1, 2: 5})
    assert [h["chunk_id"] for h in selected] == [0, 35, 36, 37, 38]


def test_cross_kb_failures_keep_order_and_metadata(pg_sessions, monkeypatch, server):
    with pg_sessions() as db:
        t, p, kb, _, policy = setup(db, monkeypatch, server)
        second = add_kb(db, t, p, provider(db, t, "other-space"), "资料乙", top_k=1)
        _, extra = add_document(db, second, "other", ["正确乙库", "正确乙库另一个片段"])
        for chunk in extra:
            chunk.embedding = vector(0, 0.9)
        db.commit()
        _, baseline = search(db, t, p)
        owner = principal(t)
        api.save_policy(p.id, policy, owner, db)
        _, partial = search(db, t, p)
        assert all(x["rerank_status"] == "scope_unapproved" for x in partial)
        assert server.calls == []
        policy.knowledge_base_ids.append(second.id)
        policy.timeout_ms = 350
        api.save_policy(p.id, policy, owner, db)
        for mode, status in [
            (401, "permission_denied"),
            (403, "permission_denied"),
            (429, "rate_limited"),
            (503, "provider_error"),
            ("duplicate", "invalid_response"),
            ("slow", "timeout"),
        ]:
            server.mode = mode
            _, hits = search(db, t, p)
            assert all(hit.pop("rerank_status") == status for hit in hits)
            assert hits == baseline
        server.mode = "unknown"
        _, hits = search(db, t, p)
        assert len(hits) == 2 and len({x["knowledge_base_id"] for x in hits}) == 2
        assert all(x["rerank_status"] == "succeeded" for x in hits)
        assert len(server.calls) == 7
        attempts = db.scalars(select(RerankAttempt)).all()
        assert len(attempts) == 7 and all(a.input_tokens is None for a in attempts)
        assert next(a for a in attempts if a.status == "timeout").latency_ms < 900


@pytest.mark.parametrize("change", ["unbind", "document", "consent", "destination"])
def test_change_during_call_discards_stale_response(pg_sessions, monkeypatch, server, change):
    with pg_sessions() as db:
        t, p, kb, document, policy = setup(db, monkeypatch, server)
        api.save_policy(p.id, policy, principal(t), db)
        tid, pid, kid, docid = t.id, p.id, kb.id, document.id

        def revoke():
            with pg_sessions.begin() as other:
                if change == "unbind":
                    other.execute(
                        delete(PersonaKnowledgeBase).where(
                            PersonaKnowledgeBase.tenant_id == tid,
                            PersonaKnowledgeBase.persona_id == pid,
                            PersonaKnowledgeBase.knowledge_base_id == kid,
                        )
                    )
                elif change == "document":
                    other.get(KnowledgeDocument, docid).status = "deleted"
                elif change == "destination":
                    other.get(ModelProvider, policy.provider_id).base_url = server.base + "/changed"
                else:
                    other.execute(
                        delete(PersonaRerankConfig).where(
                            PersonaRerankConfig.tenant_id == tid,
                            PersonaRerankConfig.persona_id == pid,
                        )
                    )

        server.during = revoke
        ctx, hits = search(db, t, p)
        if change in {"document", "unbind"}:
            assert (ctx, hits) == ("", [])
        else:
            assert all(
                h["rerank_status"] in {"configuration_changed", "provider_unavailable"}
                for h in hits
            )
            assert all("rerank_score" not in h for h in hits)
        assert len(server.calls) == 1
        assert db.scalars(select(RerankAttempt)).one().status == "succeeded"


def test_owner_scope_probe_and_platform_credential(pg_sessions, monkeypatch, server):
    with pg_sessions() as db:
        t, p, kb, _, policy = setup(db, monkeypatch, server)
        other, foreign = workspace(db, monkeypatch)
        outsider = provider(db, other, "foreign")
        otherkb = add_kb(db, other, foreign, outsider, "other")
        owner = principal(t)
        for who, pid, payload, expected in [
            (principal(t, "member"), p.id, policy, 403),
            (principal(other), p.id, policy, 404),
            (owner, p.id, policy.model_copy(update={"provider_id": outsider.id}), 409),
            (owner, p.id, policy.model_copy(update={"knowledge_base_ids": [otherkb.id]}), 409),
            (owner, p.id, policy.model_copy(update={"endpoint": server.base + "/old/rerank"}), 409),
        ]:
            with pytest.raises(HTTPException) as exc:
                api.save_policy(pid, payload, who, db)
            assert exc.value.status_code == expected
            db.rollback()
        assert not server.calls
        settings = rerank.get_settings()
        monkeypatch.setattr(settings, "rerank_base_url", server.base)
        monkeypatch.setattr(settings, "rerank_model", "platform-fixture")
        monkeypatch.setattr(settings, "rerank_credential_ref", "dedicated-reranker")
        monkeypatch.setattr(
            settings,
            "platform_credentials_json",
            '{"dedicated-reranker":"fixture-platform","embedding":"unused"}',
        )
        route = api.Destination(
            source="platform", model="platform-fixture", endpoint=policy.endpoint
        )
        with pytest.raises(HTTPException):
            api.probe(p.id, route, principal(t, "member"), db)
        assert api.probe(p.id, route, owner, db).status == "succeeded"
        assert server.calls[0][1] == "Bearer fixture-platform"
        assert server.calls[0][2]["documents"] == rerank.PROBE_DOCUMENTS
        assert server.calls[0][2]["query"] == rerank.PROBE_QUERY
        state = api.get_state(p.id, owner, db)
        assert state.config is None and state.latest_attempt.operation == "probe"
        assert "dedicated-reranker" not in state.model_dump_json()
        selected = api.Policy(**route.model_dump(), knowledge_base_ids=[kb.id])
        api.save_policy(p.id, selected, owner, db)
        monkeypatch.setattr(settings, "rerank_credential_ref", "embedding")
        _, hits = search(db, t, p)
        assert {h["rerank_status"] for h in hits} == {"configuration_changed"}
        assert len(server.calls) == 1


@pytest.mark.parametrize(
    "results",
    [
        [],
        [{"index": True, "relevance_score": 1}],
        [{"index": 1, "relevance_score": 0.3}],
        [{"index": 0, "relevance_score": float("nan")}],
        [{"index": 0, "relevance_score": True}],
        [{"index": 0, "relevance_score": "0.2"}],
        [{"index": 0, "relevance_score": float("inf")}],
    ],
)
def test_only_complete_finite_index_permutations_are_accepted(results):
    with pytest.raises(ValueError):
        rerank.parse_response({"results": results}, 1)
