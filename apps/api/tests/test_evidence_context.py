from types import SimpleNamespace
from uuid import uuid4
from xml.etree import ElementTree

import pytest
from app.billing.metering import estimate_input_token_upper_bound
from app.knowledge import embeddings, evidence, retrieval
from app.knowledge.evidence import RAG_INTRO, expanded_context, neighbors, wire_cost
from app.models.catalog import PersonaKnowledgeBase
from app.models.knowledge import KnowledgeIndexChunk, KnowledgeIndexState
from sqlalchemy import delete
from test_chinese_bm25 import add_document
from test_cross_kb_retrieval import add_kb, provider, provider_stub, vector, workspace
from test_knowledge_index_retrieval import create_shadow
from test_knowledge_postgres import postgres_session_factory

pg_sessions = postgres_session_factory


def metadata(i, text, section="refund", *, origin=0, block=None, line=12):
    return {
        "parser_version": "structured_v1",
        "parent_section_id": section,
        "heading_path": ["售后", section],
        "index_prefix": "售后 > " + section,
        "source_spans": [
            {
                "block_index": i if block is None else block,
                "start": origin,
                "end": origin + len(text),
                "chunk_start": 0,
                "chunk_end": len(text),
                "line_start": line,
                "line_end": line + text[:-1].count("\n"),
            }
        ],
    }


def anchor(i, text, *, seed=None, meta=None):
    row = dict(seed or {})
    row.update(
        chunk_id=uuid4(),
        chunk_index=i,
        content=text,
        snippet=text[:700],
        metadata=meta if meta is not None else metadata(i, text),
        score=1,
        source_type="md",
        source_url=None,
        document_name="客服手册",
        knowledge_base_name="售后",
        page_number=None,
        sheet_name=None,
        slide_number=None,
    )
    if seed is None:
        row.update(
            knowledge_base_id=uuid4(),
            document_id=uuid4(),
            release_id=uuid4(),
            document_index_version=3,
        )
    return row


def actual_passages(context, citations):
    xml = ElementTree.fromstring(context[context.index("<untrusted_knowledge_context>") :])
    assert [int(b.attrib["index"]) for b in xml] == [c["index"] for c in citations]
    texts = []
    for block, citation in zip(xml, citations, strict=True):
        rendered = [el.text for el in block.findall("content/passage")]
        assert rendered == [p["text"] for p in citation["context_passages"]]
        assert citation["snippet"] in next(
            p["text"] for p in citation["context_passages"] if p["kind"] == "match"
        )
        texts.extend(rendered)
    return texts


def test_source_ranges_deduplicate_and_keep_separate_documents():
    left = anchor(0, "ABCDE", meta=metadata(0, "ABCDE", origin=0, block=7))
    right = anchor(1, "DEFGH", seed=left, meta=metadata(1, "DEFGH", origin=3, block=7))
    separate = anchor(0, "ABCDE", meta=metadata(0, "ABCDE", origin=0, block=7))
    ctx, cites = expanded_context(
        [(left, [(right, "section")]), (right, [(left, "section")]), (separate, [])],
        "FGH",
        4096,
        14000,
    )
    assert actual_passages(ctx, cites) == ["ABCDE", "FGH", "ABCDE"]
    span = cites[1]["source_spans"][0]
    assert (span["start"], span["end"], span["chunk_start"], span["chunk_end"]) == (5, 8, 2, 5)
    assert cites[1]["document_index_version"] == 3
    assert cites[1]["index_release_id"] == str(left["release_id"])


def test_overlapping_source_spans_within_one_chunk():
    meta = metadata(0, "ABCDE", block=7)
    meta["source_spans"].append(dict(block_index=7, start=3, end=8, chunk_start=7, chunk_end=12))
    row = anchor(0, "ABCDE\n\nDEFGH", meta=meta)
    ctx, cites = expanded_context([(row, [])], "FGH", 4096, 14000)
    assert actual_passages(ctx, cites) == ["ABCDE", "FGH"]
    second = cites[0]["context_passages"][1]["source_spans"][0]
    assert (second["start"], second["end"], second["chunk_start"], second["chunk_end"]) == (
        5,
        8,
        9,
        12,
    )


def test_clipping_keeps_matching_sentence_escaped_and_references_only_used_offsets():
    query = "AX-900"
    lead = "普通说明" * 360 + "。\n"
    gold = "AX-900 退货条件为原厂封签完整，金额须小于 <800 & 大于 0。"
    content = lead + gold + "\n" + "无关事项" * 360
    hit = anchor(0, content)
    hit["metadata"]["index_prefix"] = "商品 | 保修期限"
    ctx, cites = expanded_context([(hit, [])], query, 1500, 14000)
    assert actual_passages(ctx, cites) == [gold]
    assert "商品 | 保修期限" in ctx and "&lt;800 &amp;" in ctx
    assert wire_cost(RAG_INTRO + ctx) <= 1500
    p = cites[0]["context_passages"][0]
    assert p["text"] == content[p["chunk_start"] : p["chunk_end"]]
    s = cites[0]["source_spans"][0]
    assert (s["start"], s["end"], s["line_start"], s["line_end"]) == (
        len(lead),
        len(lead) + len(gold),
        13,
        13,
    )
    assert "普通说明" not in ctx and "无关事项" not in ctx


def test_tight_budget_continues_to_shorter_anchor_and_charges_the_complete_prompt():
    long = anchor(0, "长" * 2900)
    short = anchor(1, '签收后七天内提交 "订单号"。', seed=long)
    ctx, cites = expanded_context([(long, []), (short, [])], "退货", 1200, 14000)
    assert actual_passages(ctx, cites) == [short["content"]]
    assert cites[0]["index"] == 1 and cites[0]["chunk_id"] == str(short["chunk_id"])
    baseline = [{"role": "system", "content": "客服"}, {"role": "user", "content": "七天吗？"}]
    base = estimate_input_token_upper_bound(baseline)
    total = estimate_input_token_upper_bound(
        [{**baseline[0], "content": "客服" + RAG_INTRO + ctx}, baseline[1]]
    )
    assert total - base == wire_cost(RAG_INTRO + ctx)
    model = SimpleNamespace(knowledge_context_tokens=1200, model_context_window=1800)
    assert evidence.answer_budget(model, base, 900) == 1800 - base - 900
    exact = total - base
    assert expanded_context([(short, [])], "七天", exact, len(ctx))[0] == ctx
    assert expanded_context([(short, [])], "七天", exact - 1, len(ctx)) == ("", [])
    assert expanded_context([(short, [])], "七天", exact, len(ctx) - 1) == ("", [])


def test_parent_window_boundaries_and_manual_source_provenance():
    first = anchor(0, "头")
    rows = {i: anchor(i, str(i), seed=first) for i in range(9)}
    assert [(r["chunk_index"], kind) for r, kind in neighbors(rows[3], rows)] == [
        (2, "neighbor"),
        (4, "neighbor"),
    ]
    rows[1]["metadata"]["faq_question"] = "另一问题"
    rows[5]["metadata"]["table_id"] = "other-table"
    assert [(r["chunk_index"], kind) for r, kind in neighbors(rows[3], rows)] == [
        (2, "section"),
        (4, "section"),
    ]
    manual = anchor(
        1,
        "人工修正的 <政策>",
        meta={
            "content_origin": "manual",
            "source_chunk_ids": ["source"],
            "original_locations": [{"page_number": 7}],
        },
    )
    assert neighbors(manual, {0: first, 1: manual}) == []
    ctx, cites = expanded_context([(manual, [])], "政策", 3000, 14000)
    assert actual_passages(ctx, cites) == [manual["content"]]
    p = cites[0]["context_passages"][0]
    assert p["content_origin"] == "manual" and p["original_locations"] == [{"page_number": 7}]
    assert "source_spans" not in p and "source_spans" not in cites[0]


def make_published(db, monkeypatch):
    t, p = workspace(db, monkeypatch)
    p.knowledge_context_mode = "section_window"
    model = provider(db, t, "embedding")
    kb = add_kb(db, t, p, model, "业务库", top_k=1)
    doc, _ = add_document(db, kb, "售后", ["撤下的旧版价格"])
    add_document(db, kb, "同库其他文档", ["未发布到本版本的文档"])
    profile = embeddings.freeze_embedding_profile(db, kb)
    rel, first = create_shadow(db, kb, doc, profile, 1)
    texts = [
        "签收七日内可申请。",
        "售后换货请上传订单号。",
        "刻字定制品不适用。",
        "另一个章节内容。",
    ]
    rows = []
    for i, text in enumerate(texts):
        ch = (
            first
            if i == 0
            else KnowledgeIndexChunk(
                id=uuid4(),
                tenant_id=t.id,
                knowledge_base_id=kb.id,
                document_id=doc.id,
                release_id=rel.id,
                chunk_index=i,
                content_hash="a" * 64,
            )
        )
        ch.content = text
        ch.metadata_json = metadata(i, text, "政策" if i < 3 else "其他")
        ch.embedding = vector(0, 1 if i == 1 else 0.5)
        db.add(ch)
        rows.append(ch)
    db.add(
        KnowledgeIndexState(
            tenant_id=t.id,
            knowledge_base_id=kb.id,
            active_release_id=rel.id,
            generation=1,
            last_revision=1,
        )
    )
    db.commit()
    shadow, draft = create_shadow(db, kb, doc, profile, 2)
    draft.content = "未发布政策"
    db.commit()
    return t, p, kb, doc, rel, shadow, rows


def test_postgres_cross_paragraph_policy_only_from_published_authorized_document(
    pg_sessions, monkeypatch
):
    with pg_sessions() as db:
        t, p, kb, _, rel, _, rows = make_published(db, monkeypatch)
        other, foreign = workspace(db, monkeypatch)
        unrelated = add_kb(db, other, foreign, provider(db, other, "unrelated"), "foreign")
        add_document(db, unrelated, "外部文档", ["跨租户保密"])
        hidden = add_kb(db, t, None, provider(db, t, "hidden"), "未绑定")
        add_document(db, hidden, "隐藏文档", ["未绑定资料"])
        calls = provider_stub(monkeypatch)
        params = dict(tenant_id=t.id, persona_id=p.id, query=rows[1].content)
        old, matched = retrieval.retrieve_persona_context(db, **params)
        assert rows[1].content in old and rows[0].content not in old and len(matched) == 1
        ctx, cites = retrieval.retrieve_persona_context(db, **params, context_token_budget=4096)
        assert actual_passages(ctx, cites) == [c.content for c in rows[:3]]
        assert len(cites) == 1 and cites[0]["index_release_id"] == str(rel.id)
        assert [a["kind"] for a in cites[0]["context_passages"]] == ["section", "match", "section"]
        assert all(
            word not in ctx
            for word in ("未发布政策", "旧版价格", "另一个章节", "跨租户保密", "未绑定资料")
        )
        assert len(calls) == 2
        assert retrieval.retrieve_persona_context(db, **params, context_token_budget=10) == ("", [])
        assert len(calls) == 2


def test_mixed_legacy_and_published_windows_keep_provenance_in_their_own_document(
    pg_sessions, monkeypatch
):
    with pg_sessions() as db:
        tenant, persona, _, _, release, _, structured = make_published(db, monkeypatch)
        legacy = add_kb(db, tenant, persona, provider(db, tenant, "legacy"), "旧库", top_k=2)
        legacy.retrieval_score_threshold = 0.95
        doc, chunks = add_document(
            db, legacy, "旧手册", ["旧版条件", structured[1].content, "旧版例外"]
        )
        for i, chunk in enumerate(chunks):
            chunk.embedding = vector(0 if i == 1 else 1)
        db.commit()
        provider_stub(monkeypatch)
        ctx, cites = retrieval.retrieve_persona_context(
            db,
            tenant_id=tenant.id,
            persona_id=persona.id,
            query=structured[1].content,
            context_token_budget=4096,
        )
        actual_passages(ctx, cites)
        assert len(cites) == 2
        by_doc = {c["document_id"]: c for c in cites}
        published = by_doc[str(structured[0].document_id)]
        assert published["index_release_id"] == str(release.id)
        assert [p["text"] for p in published["context_passages"]] == [
            c.content for c in structured[:3]
        ]
        old = by_doc[str(doc.id)]
        assert old["document_index_version"] == 1 and "index_release_id" not in old
        assert [p["text"] for p in old["context_passages"]] == [c.content for c in chunks]
        assert [p["kind"] for p in old["context_passages"]] == ["neighbor", "match", "neighbor"]
        assert all("source_spans" not in p for p in old["context_passages"])


@pytest.mark.parametrize(
    "change", ["unbind", "disable", "mode", "publish", "reindex", "delete_document"]
)
def test_changed_authority_or_version_suppresses_anchor_and_neighbors(
    pg_sessions, monkeypatch, change
):
    with pg_sessions() as db:
        t, p, kb, doc, _, shadow, _ = make_published(db, monkeypatch)
        provider_stub(monkeypatch)
        original = retrieval._evidence_windows

        def change_before_expansion(db, tenant_id, persona_id, hits):
            with pg_sessions.begin() as writer:
                if change == "unbind":
                    writer.execute(
                        delete(PersonaKnowledgeBase).where(
                            PersonaKnowledgeBase.tenant_id == t.id,
                            PersonaKnowledgeBase.persona_id == p.id,
                        )
                    )
                elif change == "disable":
                    writer.get(type(p), p.id).enabled = False
                elif change == "mode":
                    writer.get(type(p), p.id).knowledge_context_mode = "matched_only"
                elif change == "publish":
                    writer.get(KnowledgeIndexState, (t.id, kb.id)).active_release_id = shadow.id
                elif change == "reindex":
                    writer.get(type(doc), doc.id).active_index_version += 1
                else:
                    writer.get(type(doc), doc.id).status = "deleted"
            return original(db, tenant_id, persona_id, hits)

        monkeypatch.setattr(retrieval, "_evidence_windows", change_before_expansion)
        assert retrieval.retrieve_persona_context(
            db,
            tenant_id=t.id,
            persona_id=p.id,
            query="售后换货请上传订单号。",
            context_token_budget=4096,
        ) == ("", [])
