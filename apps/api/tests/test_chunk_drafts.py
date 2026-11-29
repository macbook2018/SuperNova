import hashlib
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
import test_knowledge
import test_knowledge_index_api
import test_knowledge_postgres
from app.api.deps import get_db
from app.knowledge import index_worker
from app.knowledge.embeddings import EmbeddingBatch, embedding_fingerprint
from app.main import app
from app.models.chunk_drafts import ChunkDraft, ChunkDraftChange, DraftChunk
from app.models.identity import TenantMembership
from app.models.knowledge import (
    KnowledgeChunk,
    KnowledgeDocument,
    KnowledgeDocumentIndexRevision,
    KnowledgeIndexRelease,
)
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.orm import sessionmaker

knowledge_client = test_knowledge.client
workspace = test_knowledge_index_api.workspace
postgres_session_factory = test_knowledge_postgres.postgres_session_factory


def _document(workspace, content="甲😀乙丙", *, proven=True):
    client, auth, base, sessions = workspace
    doc_id = test_knowledge_index_api._ready_document(client, auth, base, sessions)
    with sessions() as db:
        doc = db.get(KnowledgeDocument, doc_id)
        first = db.scalar(select(KnowledgeChunk).where(KnowledgeChunk.document_id == doc.id))
        first.content = content
        first.content_hash = hashlib.sha256(content.encode()).hexdigest()
        first.metadata_json = {"page_number": 3}
        doc.chunk_count = 3
        for i, body in enumerate(("第二段", "未改动"), 1):
            db.add(
                KnowledgeChunk(
                    tenant_id=doc.tenant_id,
                    knowledge_base_id=doc.knowledge_base_id,
                    document_id=doc.id,
                    index_version=1,
                    chunk_index=i,
                    content=body,
                    content_hash=hashlib.sha256(body.encode()).hexdigest(),
                    embedding=[0.25] * 1536,
                    metadata_json={"page_number": i + 3},
                )
            )
        if proven:
            from app.knowledge.indexing import freeze_embedding_profile

            fingerprint = embedding_fingerprint(freeze_embedding_profile(db, None))
            db.add(
                KnowledgeDocumentIndexRevision(
                    tenant_id=doc.tenant_id,
                    knowledge_base_id=doc.knowledge_base_id,
                    document_id=doc.id,
                    index_version=1,
                    source_sha256=doc.sha256,
                    chunk_count=3,
                    reader_fingerprint=fingerprint,
                    profile_origin="generated",
                )
            )
        db.commit()
    return f"{base}/documents/{doc_id}"


def _post(client, auth, path, body, status=200):
    res = client.post(path, headers=auth, json=body)
    assert res.status_code == status, res.text
    return res.json()


def _get(client, auth, path):
    res = client.get(path, headers=auth)
    assert res.status_code == 200, res.text
    return res.json()


def _open(workspace, doc):
    client, auth, _, _ = workspace
    live = _get(client, auth, doc + "/chunks")
    drafts = doc + "/chunk-drafts"
    state = _post(client, auth, drafts, {"snapshot": live["snapshot"]})
    return live, drafts + "/" + state["id"]


def test_edit_split_merge_scope_and_history(workspace):
    client, auth, base, sessions = workspace
    doc = _document(workspace)
    live, draft = _open(workspace, doc)
    assert _open(workspace, doc)[1] == draft
    gate = {"snapshot": live["snapshot"], "revision": 0}
    changes = draft + "/changes"
    first, second, third = live["items"]
    _post(
        client,
        auth,
        changes,
        {**gate, "change": {"kind": "merge", "chunk_id": first["id"], "next_id": third["id"]}},
        422,
    )
    split = {"kind": "split", "chunk_id": first["id"], "at": 2}
    _post(client, auth, changes, {**gate, "change": split})
    _post(client, auth, changes, {**gate, "change": split}, 409)
    assert client.get(draft + "?revision=0", headers=auth).status_code == 409
    page = _get(client, auth, draft + "?revision=1&limit=2")
    assert [row["content"] for row in page["items"]] == ["甲😀", "乙丙"]
    assert page["item_count"] == 4 and all(r["content_origin"] == "manual" for r in page["items"])
    left, right = page["items"]
    edit = {"kind": "edit", "chunk_id": left["id"], "content": "修订甲"}
    _post(client, auth, changes, {**gate, "revision": 1, "change": edit})
    _post(
        client,
        auth,
        changes,
        {
            **gate,
            "revision": 2,
            "change": {"kind": "merge", "chunk_id": right["id"], "next_id": second["id"]},
        },
    )
    page = _get(client, auth, draft)
    assert [r["content"] for r in page["items"]] == ["修订甲", "乙丙\n\n第二段", "未改动"]
    assert page["items"][1]["locations"] == [{"page_number": 3}, {"page_number": 4}]
    assert _get(client, auth, doc + "/chunks") == live
    log = _get(client, auth, changes + "?before=3&limit=1")
    assert log[0]["operation"] == "edit" and log[0]["before"][0]["content"] == "甲😀"
    assert log[0]["after"][0]["content"] == "修订甲" and log[0]["actor_id"]
    assert len(_get(client, auth, doc + "/chunk-drafts")) == 1
    other = test_knowledge.headers(test_knowledge.register(client, "other-draft@example.com"))
    assert client.get(changes, headers=other).status_code == 404
    other_doc = draft.replace(doc.split("/")[-1], str(uuid4()))
    assert client.get(other_doc, headers=auth).status_code == 404
    with sessions() as db:
        tenant = UUID(_get(client, auth, "/auth/me")["tenant"]["id"])
        membership = db.scalar(select(TenantMembership).where(TenantMembership.tenant_id == tenant))
        membership.role = "member"
        db.commit()
    for url in (draft, changes, doc + "/chunk-drafts"):
        assert client.get(url, headers=auth).status_code == 403
    _post(client, auth, draft + "/prepare", {**gate, "revision": 3}, 403)
    assert _get(client, auth, doc + "/chunks") == live


def _worker(workspace, monkeypatch):
    with workspace[3]() as db:
        factory = sessionmaker(db.get_bind(), expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(index_worker, "SessionLocal", factory)
    monkeypatch.setattr(index_worker, "resolve_snapshot_embedding_config", lambda *_: object())
    monkeypatch.setattr("app.knowledge.indexing.resolve_snapshot_embedding_config", lambda *_: None)
    sent = []

    def embed(config, texts, on_batch):
        sent.extend(texts)
        on_batch()
        return EmbeddingBatch([[0.5] * 1536 for _ in texts], 0, True, int(bool(texts)))

    monkeypatch.setattr(index_worker, "embed_texts", embed)
    return sent


@pytest.mark.parametrize("proven", [True, False])
def test_frozen_candidate_incremental_vectors_publish_restore(workspace, monkeypatch, proven):
    client, auth, base, sessions = workspace
    doc = _document(workspace, proven=proven)
    live, draft = _open(workspace, doc)
    sent = _worker(workspace, monkeypatch)
    gate = {"snapshot": live["snapshot"], "revision": 0}
    change = {"kind": "edit", "chunk_id": live["items"][0]["id"], "content": "新规则"}
    _post(client, auth, draft + "/changes", {**gate, "change": change})
    gate["revision"] = 1
    _post(client, auth, draft + "/prepare", gate, 202)
    _post(client, auth, draft + "/prepare", gate, 202)
    _post(client, auth, draft + "/changes", {**gate, "change": change}, 409)
    _post(client, auth, draft + "/publish", gate, 409)
    index_worker.process(*index_worker.claim())
    assert _get(client, auth, draft)["candidate_status"] == "ready"
    assert sent == (["新规则"] if proven else ["新规则", "第二段", "未改动"])
    assert _get(client, auth, doc + "/chunks") == live
    with sessions() as db:
        release = db.scalar(select(KnowledgeIndexRelease))
        release_id = str(release.id)
    _post(
        client,
        auth,
        base + f"/index-versions/{release_id}/publish",
        {"expected_generation": 0},
        409,
    )
    published = _post(client, auth, draft + "/publish", gate)
    assert _post(client, auth, draft + "/publish", gate) == published
    active = _get(client, auth, doc + "/chunks")
    assert (
        active["items"][0]["content"] == "新规则"
        and active["edited_draft_id"] == draft.split("/")[-1]
    )
    body = {"snapshot": active["snapshot"]}
    _post(client, auth, draft + "/restore", {"snapshot": gate["snapshot"]}, 409)
    _post(client, auth, draft + "/restore", body)
    _post(client, auth, draft + "/restore", body, 409)
    _post(client, auth, draft + "/publish", gate, 409)
    assert _get(client, auth, doc + "/chunks")["items"] == live["items"]
    assert _get(client, auth, doc + "/chunk-drafts")[0]["candidate_status"] == "published"


def test_concurrent_writers_and_legacy_soft_delete(postgres_session_factory, monkeypatch):
    factory = postgres_session_factory

    def db_override():
        with factory() as db:
            yield db

    app.dependency_overrides[get_db] = db_override
    monkeypatch.setattr("app.api.knowledge.put_object", lambda *_: None)
    try:
        with TestClient(app) as client:
            tokens = test_knowledge.register(client, "writers@example.com")
            auth = test_knowledge.headers(tokens)
            kb = test_knowledge.create_kb(client, tokens)
            workspace = client, auth, "/knowledge-bases/" + kb["id"], factory
            doc = _document(workspace, proven=False)
            live, draft = _open(workspace, doc)
            barrier = Barrier(2)

            def edit(value):
                barrier.wait(timeout=5)
                return client.post(
                    draft + "/changes",
                    headers=auth,
                    json={
                        "snapshot": live["snapshot"],
                        "revision": 0,
                        "change": {
                            "kind": "edit",
                            "chunk_id": live["items"][0]["id"],
                            "content": value,
                        },
                    },
                ).status_code

            with ThreadPoolExecutor(max_workers=2) as pool:
                assert sorted(pool.map(edit, ["窗口一", "窗口二"])) == [200, 409]
            assert len(_get(client, auth, draft + "/changes")) == 1
            # Simulate a worker from before the draft feature, including its soft delete.
            with factory.begin() as db:
                row = db.get(KnowledgeDocument, UUID(doc.split("/")[-1]))
                row.status = "deleted"
            with factory() as db:
                for model in (ChunkDraft, DraftChunk, ChunkDraftChange):
                    assert db.scalar(select(func.count()).select_from(model)) == 0
    finally:
        app.dependency_overrides.pop(get_db, None)


def test_build_failure_retry_and_further_edits_keep_other_document(workspace, monkeypatch):
    client, auth, _, sessions = workspace
    doc = _document(workspace)
    live, draft = _open(workspace, doc)
    sent = _worker(workspace, monkeypatch)
    original_embed = index_worker.embed_texts
    with sessions() as db:
        first = db.get(KnowledgeDocument, UUID(doc.split("/")[-1]))
        second = KnowledgeDocument(
            id=uuid4(),
            tenant_id=first.tenant_id,
            knowledge_base_id=first.knowledge_base_id,
            original_filename="second.txt",
            source_type="upload",
            object_key=str(uuid4()),
            mime_type="text/plain",
            file_size_bytes=8,
            sha256=hashlib.sha256(b"separate").hexdigest(),
            active_index_version=1,
            pending_index_version=1,
            chunk_count=1,
            status="ready",
        )
        db.add(second)
        db.flush()
        db.add(
            KnowledgeChunk(
                tenant_id=second.tenant_id,
                knowledge_base_id=second.knowledge_base_id,
                document_id=second.id,
                index_version=1,
                chunk_index=0,
                content="separate",
                content_hash=second.sha256,
                embedding=[0.75] * 1536,
                metadata_json={},
            )
        )
        db.commit()
        second_path = doc.rsplit("/", 1)[0] + "/" + str(second.id)
    version = {"snapshot": live["snapshot"], "revision": 0}
    change = {"kind": "edit", "chunk_id": live["items"][0]["id"], "content": "改写一"}
    _post(client, auth, draft + "/changes", {**version, "change": change})
    version["revision"] = 1
    _post(client, auth, draft + "/prepare", version, 202)

    def run_jobs():
        while claimed := index_worker.claim():
            index_worker.process(*claimed)

    def fail(*args, **kwargs):
        raise ValueError("fixture_provider_failure")

    monkeypatch.setattr(index_worker, "embed_texts", fail)
    run_jobs()
    assert _get(client, auth, draft)["candidate_status"] == "failed"
    assert _get(client, auth, doc + "/chunks") == live
    monkeypatch.setattr(index_worker, "embed_texts", original_embed)
    _post(client, auth, draft + "/prepare", version, 202)
    run_jobs()
    assert set(sent) == {"改写一", "separate"}
    ready = _get(client, auth, draft)
    assert ready["candidate_status"] == "ready"
    change.update(chunk_id=ready["items"][0]["id"], content="改写二")
    _post(client, auth, draft + "/changes", {**version, "change": change})
    version["revision"] = 2
    _post(client, auth, draft + "/publish", version, 409)
    _post(client, auth, draft + "/prepare", version, 202)
    run_jobs()
    _post(client, auth, draft + "/publish", version)
    assert _get(client, auth, second_path + "/chunks")["items"][0]["content"] == "separate"
    previous, next_draft = _open(workspace, second_path)
    next_version = {"snapshot": previous["snapshot"], "revision": 0}
    _post(
        client,
        auth,
        next_draft + "/changes",
        {
            **next_version,
            "change": {
                "kind": "edit",
                "chunk_id": previous["items"][0]["id"],
                "content": "独立文档",
            },
        },
    )
    next_version["revision"] = 1
    sent.clear()
    _post(client, auth, next_draft + "/prepare", next_version, 202)
    run_jobs()
    assert sent == ["独立文档"]
    _post(client, auth, next_draft + "/publish", next_version)
    assert _get(client, auth, doc + "/chunks")["items"][0]["content"] == "改写二"
