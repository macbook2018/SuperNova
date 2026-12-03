"""HTTP smoke test for the disposable development Compose stack."""

import argparse
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from uuid import uuid4

import httpx

LOCAL_PROVIDER = "http://127.0.0.1:18365/v1"
EVIDENCE = "退货审批后七个工作日到账。"
SECTION_QUERY = "旗舰闪换怎么申请？"
SECTION_PARTS = (
    "签收七天内可以申请。" + "请保留外包装和随附凭证。" * 4,
    SECTION_QUERY + "请提交订单号和商品照片。" * 4,
    "刻字定制品不适用。" + "已拆封配件将按购买时说明处理。" * 4,
)
OTHER_SECTION = "仓储仅限内部盘点。"
FOLLOWUP_PARENT = "专业版能退货吗？"
FOLLOWUP_QUERY = "那运费呢？"
SWITCH_QUERY = "那标准版的运费呢？"
STANDARD = "那运费呢？标准版退货运费由买家承担。"
PRO = "专业版退货邮费由商家承担。"


class FixtureProvider(BaseHTTPRequestHandler):
    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        if self.headers.get("Authorization") != "Bearer compose-fixture":
            return self.send_error(401)
        if self.path == "/v1/embeddings" and payload.get("dimensions") == 1536:
            if any(FOLLOWUP_PARENT in text for text in payload["input"]):
                return self.send_error(422, "customer history sent to embedding provider")
            result = {
                "data": [
                    {
                        "index": i,
                        "embedding": (
                            [0.0, 1.0] if SECTION_QUERY in text or PRO in text else [1.0, 0.0]
                        )
                        + [0.0] * 1534,
                    }
                    for i, text in enumerate(payload["input"])
                ],
                "usage": {"prompt_tokens": 10},
            }
        elif self.path == "/v1/rerank" and payload.get("model") == "fixture-rerank":
            docs = payload["documents"]
            if FOLLOWUP_PARENT in payload["query"]:
                return self.send_error(422, "customer history sent to reranker")
            assert payload["top_n"] == len(docs) and payload["return_documents"] is False
            if payload["query"] == SECTION_QUERY and docs != [SECTION_PARTS[1]]:
                return self.send_error(422, "expanded evidence sent to reranker")
            result = {
                "results": [
                    {"index": i, "relevance_score": 0.9 if "上海仓库" in s or "巴黎" in s else 0.2}
                    for i, s in enumerate(docs)
                ],
                "meta": {"tokens": {"input_tokens": 11}},
            }
        elif self.path == "/v1/chat/completions":
            system = payload["messages"][0]["content"]
            latest = payload["messages"][-1]["content"]
            if latest in (FOLLOWUP_QUERY, SWITCH_QUERY):
                last_name = payload["messages"][-1].get("name")
                has_topic = any(
                    m["role"] == "user"
                    and m["content"] == FOLLOWUP_PARENT
                    and m.get("name") == last_name
                    for m in payload["messages"][:-1]
                )
                selected = PRO if latest == FOLLOWUP_QUERY and has_topic else STANDARD
                other = STANDARD if selected == PRO else PRO
                if selected not in system or other in system:
                    return self.send_error(
                        422, "answer model did not receive the applicable policy"
                    )
            elif latest == SECTION_QUERY:
                if OTHER_SECTION in system or not all(part in system for part in SECTION_PARTS):
                    return self.send_error(422, "missing or unrelated policy clause")
            elif EVIDENCE not in system:
                return self.send_error(422, "missing evidence in model context")
            if payload.get("stream"):
                chunk = {"choices": [{"index": 0, "delta": {"content": "七个工作日。"}}]}
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode())
                return
            result = {
                "choices": [
                    {"index": 0, "message": {"role": "assistant", "content": "七个工作日。"}}
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 3, "total_tokens": 23},
            }
        else:
            return self.send_error(400)
        body = json.dumps(result).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def request(client, method, path, **kwargs):
    response = client.request(method, path, **kwargs)
    if not response.is_success:
        raise RuntimeError(f"{method} {path}: {response.status_code} {response.text[:400]}")
    return response.json()


def wait_ready(read_status):
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        status = read_status()
        if status == "ready":
            return
        if status in {"failed", "cancelled", "dead_letter"}:
            raise RuntimeError(f"Unexpected terminal status: {status}")
        time.sleep(0.5)
    raise TimeoutError(f"Timed out waiting for ready (last status: {status})")


def run_smoke(client, parser_version):
    tokens = request(
        client,
        "POST",
        "/auth/register",
        json={
            "email": f"index-{uuid4().hex}@example.com",
            "password": "compose-only-fixture-password",
            "display_name": "Index smoke",
        },
    )
    client.headers["Authorization"] = f"Bearer {tokens['access_token']}"
    # The disposable Compose database contains the published paid plans after migrations.
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from app.db.session import SessionLocal
    from app.models.billing import BillingPlan, TenantSubscription
    from sqlalchemy import select

    with SessionLocal() as db:
        plan = db.scalars(select(BillingPlan).where(BillingPlan.code == "ai-standard-month")).one()
        now = datetime.now(UTC)
        db.add(TenantSubscription(tenant_id=UUID(tokens["tenant"]["id"]), plan_id=plan.id,
                                  status="granted", current_period_start=now,
                                  current_period_end=now + timedelta(days=1)))
        db.commit()
    provider = request(
        client,
        "POST",
        "/model-providers",
        json={
            "name": "Compose fixture",
            "base_url": LOCAL_PROVIDER,
            "api_key": "compose-fixture",
        },
    )
    kb = request(
        client,
        "POST",
        "/knowledge-bases",
        json={
            "name": "Smoke",
            "embedding_source": "byok",
            "embedding_provider_id": provider["id"],
            "embedding_model_name": "fixture-1536",
        },
    )
    base = f"/knowledge-bases/{kb['id']}"
    versions = base + "/index-versions"
    doc = request(
        client,
        "POST",
        base + "/documents/upload",
        files={
            "file": ("refund.md", ("# 退货规则\n\n" + EVIDENCE).encode(), "text/markdown"),
        },
    )
    wait_ready(
        lambda: next(
            d["status"] for d in request(client, "GET", base + "/documents") if d["id"] == doc["id"]
        )
    )

    lexical_url = base + "/lexical-index"
    bm25 = "bm25_zh_v1"

    def await_lexical():
        wait_ready(lambda: request(client, "GET", lexical_url)["status"])

    def search(expected_method=None):
        hit = request(client, "POST", base + "/search", json={"query": "退货多久到账"})["hits"][0]
        assert hit["document_id"] == doc["id"] and EVIDENCE in hit["snippet"]
        if expected_method == bm25:
            assert hit["metadata"]["lexical_method"] == bm25
            assert hit["metadata"]["bm25_score"] > 0 and hit["metadata"]["rrf_score"] > 0
        elif expected_method == "pg_trgm":
            assert "bm25_score" not in hit["metadata"]
        return hit["chunk_id"]

    document = f"{base}/documents/{doc['id']}"
    preview_url = document + "/chunks"
    legacy_id = search("pg_trgm")
    assert request(client, "GET", lexical_url)["status"] == "off"
    request(client, "PUT", lexical_url, json={"algorithm": bm25})
    await_lexical()
    assert search(bm25) == legacy_id
    legacy_page = request(client, "GET", preview_url)
    assert legacy_id in {c["id"] for c in legacy_page["items"]}
    assert legacy_page["active_release_id"] is None
    generation = request(client, "GET", versions)["generation"]
    candidate = request(
        client,
        "POST",
        versions,
        json={
            "request_key": uuid4().hex,
            "expected_generation": generation,
            "config": {"parser_version": parser_version},
        },
    )
    detail = versions + "/" + candidate["id"]
    wait_ready(lambda: request(client, "GET", detail)["status"])
    assert search() == legacy_id, "Unpublished candidate was served"
    assert request(client, "GET", preview_url) == legacy_page
    published = request(
        client,
        "POST",
        detail + "/publish",
        json={
            "expected_generation": generation,
        },
    )
    await_lexical()
    active_id = search(bm25)
    assert active_id != legacy_id, "Publish did not switch the query to the shadow chunks"
    assert client.get(preview_url, params={"snapshot": legacy_page["snapshot"]}).status_code == 409
    published_page = request(client, "GET", preview_url)
    assert published_page["active_release_id"] == candidate["id"]
    evidence = next(c for c in published_page["items"] if c["id"] == active_id)
    assert EVIDENCE in evidence["content"]
    if parser_version == "structured_v1":
        assert evidence["heading_path"] == ["退货规则"]
        assert evidence["locations"][0]["line_start"] > 1

    persona = request(
        client,
        "POST",
        "/personas",
        json={
            "name": "退货客服",
            "slug": "refund",
            "system_prompt": "依据提供的资料回答",
            "provider_id": provider["id"],
            "model_name": "fixture-chat",
            "knowledge_base_ids": [kb["id"]],
        },
    )
    key = request(client, "POST", "/api-keys", json={"name": "Smoke"})
    headers = {"Authorization": f"Bearer {key['secret']}"}
    chat = {"model": persona["slug"], "messages": [{"role": "user", "content": "退款多久到账？"}]}
    response = request(client, "POST", "/v1/chat/completions", headers=headers, json=chat)
    citation = response["supernova"]["citations"][0]
    assert citation["chunk_id"] == active_id
    assert citation["lexical_method"] == bm25 and citation["bm25_score"] > 0
    if parser_version == "structured_v1":
        assert citation["index_release_id"] == candidate["id"]
        assert citation["heading_path"] == ["退货规则"]
        assert citation["source_spans"] and citation["snippet"] == EVIDENCE
    stream = client.post("/v1/chat/completions", headers=headers, json={**chat, "stream": True})
    stream.raise_for_status()
    frames = [line[6:] for line in stream.text.splitlines() if line.startswith("data: ")]
    assert frames[-1] == "[DONE]"
    assert json.loads(frames[-2])["supernova"]["citations"][0] == citation

    # An editor changes a frozen copy; Persona and search keep serving the old release.
    drafts = document + "/chunk-drafts"
    edit_base = {"snapshot": published_page["snapshot"]}
    draft = request(client, "POST", drafts, json=edit_base)
    draft_path = drafts + "/" + draft["id"]
    changed = EVIDENCE + "退款凭证可在账单中查看。"
    request(client, "POST", draft_path + "/changes", json={
        **edit_base, "revision": 0,
        "change": {"kind": "edit", "chunk_id": active_id, "content": changed},
    })
    edit_guard = {**edit_base, "revision": 1}
    request(client, "POST", draft_path + "/prepare", json=edit_guard)
    wait_ready(lambda: request(client, "GET", draft_path)["candidate_status"])
    assert search() == active_id
    before = request(client, "POST", "/v1/chat/completions", headers=headers, json=chat)
    assert before["supernova"]["citations"][0]["chunk_id"] == active_id
    request(client, "POST", draft_path + "/publish", json=edit_guard)
    await_lexical()
    edited = request(client, "GET", preview_url)
    row = next(c for c in edited["items"] if c["content"] == changed)
    assert row["content_origin"] == "manual" and search() == row["id"]
    reply = request(client, "POST", "/v1/chat/completions", headers=headers, json=chat)
    citation = reply["supernova"]["citations"][0]
    assert citation["chunk_id"] == row["id"] and citation["content_origin"] == "manual"
    assert active_id in citation["source_chunk_ids"] and "source_spans" not in citation
    stream = client.post("/v1/chat/completions", headers=headers, json={**chat, "stream": True})
    stream.raise_for_status()
    frames = [line[6:] for line in stream.text.splitlines() if line.startswith("data: ")]
    assert json.loads(frames[-2])["supernova"]["citations"][0] == citation
    published = request(
        client, "POST", draft_path + "/restore", json={"snapshot": edited["snapshot"]}
    )
    assert search() == active_id
    assert request(client, "GET", preview_url)["items"] == published_page["items"]

    request(
        client,
        "POST",
        versions + "/rollback",
        json={
            "target_release_id": None,
            "expected_generation": published["generation"],
        },
    )
    await_lexical()
    assert search(bm25) == legacy_id, "Rollback must return the original v1 chunk ID"
    assert request(client, "PUT", lexical_url, json={"algorithm": "pg_trgm"})["status"] == "off"
    assert search("pg_trgm") == legacy_id

    restored = request(client, "GET", preview_url)
    assert restored["items"] == legacy_page["items"]
    assert restored["snapshot"] != legacy_page["snapshot"]

    # The existing document reindex API must also retain exact old chunk IDs.
    history = document + "/index-history"
    first_version = request(client, "GET", history)["active_index_version"]
    request(client, "POST", document + "/reindex")

    def read_rebuild_status():
        state = request(client, "GET", history)
        return "ready" if state["active_index_version"] > first_version else "building"

    wait_ready(read_rebuild_status)
    state = request(client, "GET", history)
    assert {r["version"] for r in state["revisions"]} >= {
        first_version,
        state["active_index_version"],
    }
    assert search() != legacy_id
    request(
        client,
        "POST",
        f"{history}/{first_version}/restore",
        json={
            "expected_active_index_version": state["active_index_version"],
            "expected_generation": state["generation"],
        },
    )
    assert search() == legacy_id, "Ordinary document rebuild did not retain original chunks"

    # Two authorized KBs with the same BYOK provider share one physical request per entry point.
    other = request(
        client,
        "POST",
        "/knowledge-bases",
        json={
            "name": "自提说明",
            "embedding_source": "byok",
            "embedding_provider_id": provider["id"],
            "embedding_model_name": "fixture-1536",
        },
    )
    other_base = f"/knowledge-bases/{other['id']}"
    pickup = request(
        client,
        "POST",
        other_base + "/documents/upload",
        files={"file": ("pickup.md", "线下自提地点为上海仓库。".encode(), "text/markdown")},
    )
    wait_ready(
        lambda: next(
            d["status"]
            for d in request(client, "GET", other_base + "/documents")
            if d["id"] == pickup["id"]
        )
    )
    request(client, "PUT", lexical_url, json={"algorithm": bm25})
    await_lexical()
    request(
        client,
        "PATCH",
        "/personas/" + persona["id"],
        json={"knowledge_base_ids": [kb["id"], other["id"]]},
    )

    def totals():
        usage = [request(client, "GET", path + "/usage") for path in (base, other_base)]
        return (
            sum(x["embedding_requests"] for x in usage),
            sum(x["retrieval_requests"] for x in usage),
        )

    before = totals()
    debug = request(
        client,
        "POST",
        "/personas/" + persona["id"] + "/knowledge-search",
        json={"query": chat["messages"][0]["content"]},
    )["citations"]
    assert debug[0]["chunk_id"] == legacy_id and debug[0]["ranking_mode"] == "cross_kb_rrf"
    assert {row["knowledge_base_id"] for row in debug} == {kb["id"], other["id"]}
    normal = request(client, "POST", "/v1/chat/completions", headers=headers, json=chat)
    assert normal["supernova"]["citations"] == debug
    stream = client.post("/v1/chat/completions", headers=headers, json={**chat, "stream": True})
    stream.raise_for_status()
    frames = [line[6:] for line in stream.text.splitlines() if line.startswith("data: ")]
    assert frames[-1] == "[DONE]" and json.loads(frames[-2])["supernova"]["citations"] == debug
    after = totals()
    assert (after[0] - before[0], after[1] - before[1]) == (3, 6)
    print("Cross-KB preview, chat and SSE citations matched with 3 physical query embeddings.")

    policy_url = "/personas/" + persona["id"] + "/knowledge-rerank"
    route = {"source": "byok", "provider_id": provider["id"], "model": "fixture-rerank",
             "endpoint": LOCAL_PROVIDER + "/rerank", "timeout_ms": 1800}
    assert request(client, "GET", policy_url)["config"] is None
    probe = request(client, "POST", policy_url + "/probe", json=route)
    assert probe["status"] == "succeeded" and probe["matched_expected"]
    request(client, "PUT", policy_url,
            json={**route, "knowledge_base_ids": [kb["id"], other["id"]]})
    ranked = request(client, "POST", "/personas/" + persona["id"] + "/knowledge-search",
                     json={"query": chat["messages"][0]["content"]})["citations"]
    assert ranked[0]["knowledge_base_id"] == other["id"] and ranked[0]["retrieval_rank"] > 1
    assert all(h["rerank_status"] == "succeeded" for h in ranked)
    normal = request(client, "POST", "/v1/chat/completions", headers=headers, json=chat)
    assert normal["supernova"]["citations"] == ranked
    stream = client.post("/v1/chat/completions", headers=headers, json={**chat, "stream": True})
    stream.raise_for_status()
    frames = [line[6:] for line in stream.text.splitlines() if line.startswith("data: ")]
    assert frames[-1] == "[DONE]" and json.loads(frames[-2])["supernova"]["citations"] == ranked
    latest = request(client, "GET", policy_url)["latest_attempt"]
    assert (latest["operation"], latest["status"], latest["input_tokens"]) == (
        "retrieval", "succeeded", 11,
    )
    # Unchanged bindings retain their consent on a normal Persona save. Removing and
    # reattaching the same KB requires a new grant.
    for ids, approved in [([other["id"], kb["id"]], 2), ([kb["id"]], 1),
                          ([kb["id"], other["id"]], 1)]:
        request(client, "PATCH", "/personas/" + persona["id"], json={"knowledge_base_ids": ids})
        assert len(request(client, "GET", policy_url)["config"]["knowledge_base_ids"]) == approved
    fallback = request(
        client,
        "POST",
        "/personas/" + persona["id"] + "/knowledge-search",
        json={"query": chat["messages"][0]["content"]},
    )["citations"]
    assert all(hit.pop("rerank_status") == "scope_unapproved" for hit in fallback)
    assert fallback == debug
    assert request(client, "DELETE", policy_url)["config"] is None
    print("Optional rerank: probe, preview/chat/SSE promotion and consent fallback passed.")
    smoke_section_context(client, provider, persona, headers, route)


def smoke_section_context(client, provider, persona, headers, route):
    kb = request(
        client,
        "POST",
        "/knowledge-bases",
        json={
            "name": "闪换政策",
            "embedding_source": "byok",
            "embedding_provider_id": provider["id"],
            "embedding_model_name": "fixture-1536",
            "chunk_size": 100,
            "chunk_overlap": 0,
            "retrieval_top_k": 1,
            "retrieval_score_threshold": 0.95,
        },
    )
    base = "/knowledge-bases/" + kb["id"]
    text = "# 闪换条款\n\n" + "\n\n".join(SECTION_PARTS) + "\n\n# 仓储\n\n" + OTHER_SECTION
    doc = request(
        client,
        "POST",
        base + "/documents/upload",
        files={"file": ("exchange.md", text.encode(), "text/markdown")},
    )
    wait_ready(
        lambda: next(
            d["status"] for d in request(client, "GET", base + "/documents") if d["id"] == doc["id"]
        )
    )
    versions = base + "/index-versions"
    generation = request(client, "GET", versions)["generation"]
    built = request(
        client,
        "POST",
        versions,
        json={
            "request_key": uuid4().hex,
            "expected_generation": generation,
            "config": {"parser_version": "structured_v1"},
        },
    )
    release = versions + "/" + built["id"]
    wait_ready(lambda: request(client, "GET", release)["status"])
    request(client, "POST", release + "/publish", json={"expected_generation": generation})
    path = "/personas/" + persona["id"]
    saved = request(client, "PATCH", path, json={"knowledge_base_ids": [kb["id"]]})
    assert saved["knowledge_context_mode"] == "matched_only"
    question = {"query": SECTION_QUERY}
    preview = path + "/knowledge-search"
    plain = request(client, "POST", preview, json=question)["citations"]
    assert len(plain) == 1 and "context_passages" not in plain[0]
    request(
        client,
        "PATCH",
        path,
        json={
            "knowledge_context_mode": "section_window",
            "knowledge_context_tokens": 4096,
            "model_context_window": 8192,
        },
    )
    request(
        client, "PUT", path + "/knowledge-rerank", json={**route, "knowledge_base_ids": [kb["id"]]}
    )
    debug = request(client, "POST", preview, json=question)
    citations = debug["citations"]
    assert len(citations) == 1 and citations[0]["rerank_status"] == "succeeded"
    assert [part["text"] for part in citations[0]["context_passages"]] == list(SECTION_PARTS)
    assert citations[0]["index_release_id"] == built["id"]
    assert 0 < debug["context_used_upper_bound"] <= debug["context_budget_tokens"] == 4096
    chat = {"model": persona["slug"], "messages": [{"role": "user", "content": SECTION_QUERY}]}
    normal = request(client, "POST", "/v1/chat/completions", json=chat, headers=headers)
    assert normal["supernova"]["citations"] == citations
    stream = client.post("/v1/chat/completions", json={**chat, "stream": True}, headers=headers)
    stream.raise_for_status()
    frames = [line[6:] for line in stream.text.splitlines() if line.startswith("data: ")]
    assert frames[-1] == "[DONE]" and json.loads(frames[-2])["supernova"]["citations"] == citations
    request(client, "PATCH", path, json={"model_context_window": 512})
    exhausted = request(client, "POST", preview, json=question)
    assert exhausted["citations"] == [] and exhausted["context_budget_tokens"] == 0
    print("Published section evidence: chat/SSE received all 3 clauses, rerank only the hit.")
    smoke_followup(client, provider, persona, headers, route)


def smoke_followup(client, provider, persona, headers, route):
    kb = request(
        client,
        "POST",
        "/knowledge-bases",
        json={
            "name": "追问对照",
            "embedding_source": "byok",
            "embedding_provider_id": provider["id"],
            "embedding_model_name": "fixture-1536",
            "retrieval_top_k": 1,
            "retrieval_score_threshold": 0.15,
        },
    )
    base = "/knowledge-bases/" + kb["id"]
    for name, clause in (("standard", STANDARD), ("pro", PRO)):
        doc = request(
            client,
            "POST",
            base + "/documents/upload",
            files={"file": (name + ".md", clause.encode(), "text/markdown")},
        )
        wait_ready(
            lambda doc_id=doc["id"]: next(
                d["status"]
                for d in request(client, "GET", base + "/documents")
                if d["id"] == doc_id
            )
        )
    versions = base + "/index-versions"
    generation = request(client, "GET", versions)["generation"]
    release = request(
        client,
        "POST",
        versions,
        json={
            "request_key": uuid4().hex,
            "expected_generation": generation,
            "config": {"parser_version": "structured_v1"},
        },
    )
    path = versions + "/" + release["id"]
    wait_ready(lambda: request(client, "GET", path)["status"])
    request(client, "POST", path + "/publish", json={"expected_generation": generation})
    path = "/personas/" + persona["id"]
    saved = request(
        client,
        "PATCH",
        path,
        json={
            "knowledge_base_ids": [kb["id"]],
            "model_context_window": 8192,
            "knowledge_context_tokens": 4096,
        },
    )
    assert saved["knowledge_query_mode"] == "latest_only"
    history = [
        {"role": "user", "content": FOLLOWUP_PARENT},
        {"role": "assistant", "content": "请问还需要了解什么？"},
    ]
    data = {"history": history, "query": FOLLOWUP_QUERY}
    preview = path + "/knowledge-search"
    raw = request(client, "POST", preview, json=data)
    assert raw["citations"][0]["snippet"] == STANDARD and "query_rewrite" not in raw
    request(client, "PATCH", path, json={"knowledge_query_mode": "followup_local_v1"})
    request(
        client, "PUT", path + "/knowledge-rerank", json={**route, "knowledge_base_ids": [kb["id"]]}
    )
    result = request(client, "POST", preview, json=data)
    hit = result["citations"][0]
    assert hit["snippet"] == PRO and hit["followup_query_rank"] == 1, result
    assert hit["context_passages"][0]["text"] == PRO and hit["index_release_id"] == release["id"]
    assert (
        result["query_rewrite"]["status"] == "applied"
        and FOLLOWUP_PARENT in result["followup_query"]
    )

    def counts():
        usage = request(client, "GET", base + "/usage")
        return usage["embedding_requests"], usage["retrieval_requests"]

    def chat(query, messages, extra_headers=None, *, identity=None, speaker_name=None):
        return request(
            client,
            "POST",
            "/v1/chat/completions",
            headers={**headers, **(extra_headers or {})},
            json={
                **(identity or {}),
                "model": persona["slug"],
                "messages": [
                    *messages,
                    {
                        "role": "user",
                        "content": query,
                        **({"name": speaker_name} if speaker_name else {}),
                    },
                ],
            },
        )

    before = counts()
    key = {"Idempotency-Key": uuid4().hex}
    normal = chat(FOLLOWUP_QUERY, history, key)
    assert normal["supernova"] == {
        "citations": result["citations"],
        "query_rewrite": result["query_rewrite"],
    }
    assert FOLLOWUP_PARENT not in json.dumps(normal["supernova"], ensure_ascii=False)
    assert chat(FOLLOWUP_QUERY, history, key) == normal
    assert counts() == tuple(n + 1 for n in before)
    stream = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={
            "model": persona["slug"],
            "messages": [*history, {"role": "user", "content": FOLLOWUP_QUERY}],
            "stream": True,
        },
    )
    stream.raise_for_status()
    frames = [line[6:] for line in stream.text.splitlines() if line.startswith("data: ")]
    assert frames[-1] == "[DONE]" and json.loads(frames[-2])["supernova"] == normal["supernova"]
    for query, messages, status in (
        (SWITCH_QUERY, history, "standalone"),
        (FOLLOWUP_QUERY, [], "no_history"),
    ):
        out = chat(query, messages)["supernova"]
        assert (
            out["query_rewrite"]["status"] == status and out["citations"][0]["snippet"] == STANDARD
        )
    group = {
        "account_wxid": "fixture-account-one",
        "user": "fixture@chatroom",
        "sender_profile": {"wxid": "buyer-b"},
    }
    different = chat(
        FOLLOWUP_QUERY,
        [{"role": "user", "content": FOLLOWUP_PARENT, "name": "buyer-a"}],
        identity=group,
        speaker_name="buyer-b",
    )["supernova"]
    assert different["query_rewrite"]["status"] == "history_boundary"
    assert different["citations"][0]["snippet"] == STANDARD
    second = chat(
        FOLLOWUP_QUERY,
        [],
        identity={**group, "account_wxid": "fixture-account-two"},
        speaker_name="buyer-b",
    )["supernova"]
    assert second["query_rewrite"]["status"] == "no_history"
    print("Follow-up retrieval: published policy, raw fallback, HTTP/SSE and replay usage passed.")


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--serve", action="store_true")
    args.add_argument("--parser-version", default="legacy")
    args.add_argument("--api", default="http://127.0.0.1:8000")
    options = args.parse_args()
    if options.serve:
        ThreadingHTTPServer(("127.0.0.1", 18365), FixtureProvider).serve_forever()
    else:
        with httpx.Client(base_url=options.api, timeout=20, trust_env=False) as client:
            run_smoke(client, options.parser_version)
        print("Knowledge upload, shadow build, publish, citations and v1 rollback passed.")
