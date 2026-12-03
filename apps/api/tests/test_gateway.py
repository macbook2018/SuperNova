import hashlib
import io
import json
import wave
from collections.abc import Generator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID, uuid4

import pysilk
import pytest
from app.api import gateway
from app.audio.silk import (
    DecodedAudioTooLargeError,
    InvalidSilkAudioError,
    decode_silk_to_wav,
)
from app.billing.metering import (
    reserve_gateway_request,
    run_billing_reconciliation,
    settle_unknown_reservation_with_usage,
)
from app.core.config import Settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app, asgi_app
from app.models.billing import (
    BillingAuditEvent,
    BillingLedgerPosting,
    BillingLedgerTransaction,
    BillingPlan,
    BillingPlanEntitlement,
    BillingRatedItem,
    BillingReservation,
    BillingReservationItem,
    BillingUsageEvent,
    PlatformModel,
    PlatformModelPrice,
    TenantSubscription,
)
from app.models.usage import UsageRecord
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Generator[TestClient, None, None]:
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_sqlite_foreign_keys(connection, _record) -> None:
        cursor = connection.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    Base.metadata.create_all(engine)
    testing_session = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )
    plan_id = uuid4()
    with testing_session() as seed_db:
        seed_db.add(
            BillingPlan(
                id=plan_id,
                code="gateway-test",
                revision=1,
                name="Gateway Test",
                billing_interval="month",
                currency="CNY",
                subscription_price_minor=0,
                status="active",
            )
        )
        seed_db.flush()
        seed_db.add_all(
            [
                BillingPlanEntitlement(
                    id=uuid4(),
                    plan_id=plan_id,
                    resource_code=resource_code,
                    unit=unit,
                    included_units=1_000_000_000,
                    hard_limit_units=None,
                    overage_rate_minor_per_unit=Decimal("0"),
                    overage_behavior="block",
                )
                for resource_code, unit in [
                    ("api_requests", "requests"),
                    ("platform_model_requests", "requests"),
                    ("platform_input_tokens", "tokens"),
                    ("platform_output_tokens", "tokens"),
                ]
            ]
        )
        seed_db.commit()
    app.state.test_session_factory = testing_session
    app.state.test_billing_plan_id = plan_id

    def override_get_db():
        with testing_session() as session:
            yield session

    app.dependency_overrides[get_db] = override_get_db
    monkeypatch.setattr(gateway, "_validate_provider_target", lambda _url: None)
    with TestClient(asgi_app, raise_server_exceptions=False) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()


def register(client: TestClient, email: str = "gateway@example.com") -> dict:
    response = client.post(
        "/auth/register",
        json={
            "email": email,
            "password": "correct-horse-battery",
            "display_name": "Gateway Owner",
        },
    )
    assert response.status_code == 201, response.text
    tokens = response.json()
    now = datetime.now(UTC)
    with app.state.test_session_factory() as seed_db:
        seed_db.add(
            TenantSubscription(
                id=uuid4(),
                tenant_id=UUID(tokens["tenant"]["id"]),
                plan_id=app.state.test_billing_plan_id,
                status="active",
                current_period_start=now - timedelta(minutes=1),
                current_period_end=now + timedelta(days=30),
            )
        )
        seed_db.commit()
    return tokens


def jwt_headers(tokens: dict) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


def create_provider(client: TestClient, tokens: dict) -> dict:
    response = client.post(
        "/model-providers",
        headers=jwt_headers(tokens),
        json={
            "name": "DeepSeek",
            "provider_type": "deepseek",
            "base_url": "https://api.deepseek.com",
            "api_key": "sk-provider-secret-1234",
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_persona(
    client: TestClient,
    tokens: dict,
    provider_id: str | None,
    slug: str = "customer-support",
    max_tokens: int = 1024,
) -> dict:
    response = client.post(
        "/personas",
        headers=jwt_headers(tokens),
        json={
            "name": "智能客服",
            "slug": slug,
            "description": "测试人格",
            "system_prompt": "你是一名耐心、专业的客服。",
            "provider_id": provider_id,
            "model_name": "deepseek-flash",
            "temperature": 0.4,
            "top_p": 0.9,
            "max_tokens": max_tokens,
            "enabled": True,
            "knowledge_base_ids": [],
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def create_api_key(client: TestClient, tokens: dict) -> str:
    response = client.post(
        "/api-keys",
        headers=jwt_headers(tokens),
        json={"name": "Gateway integration"},
    )
    assert response.status_code == 201, response.text
    return response.json()["secret"]


class FakeResponse:
    def __init__(self, payload: dict, status_code: int = 200, lines: list[str] | None = None):
        self._payload = payload
        self.status_code = status_code
        self._lines = lines or []

    def json(self) -> dict:
        return self._payload

    def iter_lines(self):
        return iter(self._lines)

    def close(self) -> None:
        return None


class FakeClient:
    calls: list[dict] = []
    response: FakeResponse | None = None

    def __init__(self, **_kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def post(self, url: str, headers: dict, json: dict):
        self.calls.append({"url": url, "headers": headers, "json": json})
        assert self.response is not None
        return self.response

    def build_request(self, method: str, url: str, **kwargs):
        return {"method": method, "url": url, **kwargs}

    def send(self, request: dict, stream: bool = False):
        self.calls.append({"request": request, "stream": stream})
        assert self.response is not None
        return self.response

    def close(self) -> None:
        return None


def test_models_uses_one_user_key_for_all_enabled_personas(client: TestClient) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    create_persona(client, owner, provider["id"], "customer-support")
    create_persona(client, owner, provider["id"], "sales-assistant")
    key = create_api_key(client, owner)

    response = client.get("/v1/models", headers={"Authorization": f"Bearer {key}"})

    assert response.status_code == 200, response.text
    assert response.json()["object"] == "list"
    assert {item["id"] for item in response.json()["data"]} == {
        "customer-support",
        "sales-assistant",
    }


def test_chat_completion_routes_persona_and_records_actual_usage(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"], max_tokens=1024)
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-test",
            "object": "chat.completion",
            "created": 1800000000,
            "model": "deepseek-flash",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "您好，有什么可以帮您？"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 23, "completion_tokens": 11, "total_tokens": 34},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "你好"}],
            "max_tokens": 4096,
            "user": "wxid_sender",
            "account_wxid": "wxid_logged_in",
            "sender_profile": {
                "wxid": "wxid_sender",
                "nickname": "张三",
                "remark": "张总",
                "labels": ["意向客户", "已成交"],
            },
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["model"] == "customer-support"
    assert response.json()["usage"]["total_tokens"] == 34
    call = FakeClient.calls[0]
    assert call["url"] == "https://api.deepseek.com/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer sk-provider-secret-1234"
    assert call["json"]["model"] == "deepseek-flash"
    assert call["json"]["max_tokens"] == 1024
    system_content = call["json"]["messages"][0]["content"]
    assert system_content.startswith("你是一名耐心、专业的客服。")
    assert '"nickname":"张三"' in system_content
    assert '"remark":"张总"' in system_content
    assert '"labels":["意向客户","已成交"]' in system_content
    assert "wxid_sender" not in system_content
    assert "wxid_logged_in" not in system_content
    assert "account_wxid" not in call["json"]
    assert "user" not in call["json"]

    summary = client.get("/usage/summary", headers=jwt_headers(owner))
    assert summary.status_code == 200, summary.text
    assert summary.json()["all_time"]["requests"] == 1
    assert summary.json()["all_time"]["total_tokens"] == 34
    assert summary.json()["all_time"]["prompt_tokens"] == 23
    assert summary.json()["all_time"]["completion_tokens"] == 11

    records = client.get("/usage/records", headers=jwt_headers(owner))
    assert records.status_code == 200
    assert records.json()[0]["persona_slug"] == "customer-support"
    assert records.json()[0]["model_source"] == "byok"
    assert records.json()[0]["platform_model_id"] is None
    assert records.json()[0]["status"] == "succeeded"


def test_streaming_chat_completion_records_usage_and_openai_done_marker(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    chunks = [
        "data: " + json.dumps(
            {
                "id": "chatcmpl-stream",
                "object": "chat.completion.chunk",
                "created": 1800000000,
                "model": "deepseek-flash",
                "choices": [{"index": 0, "delta": {"content": "你好"}, "finish_reason": None}],
            },
            ensure_ascii=False,
        ),
        "data: " + json.dumps(
            {
                "id": "chatcmpl-stream",
                "object": "chat.completion.chunk",
                "created": 1800000000,
                "model": "deepseek-flash",
                "choices": [],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            },
            ensure_ascii=False,
        ),
        "data: [DONE]",
    ]
    FakeClient.calls = []
    FakeClient.response = FakeResponse({}, lines=chunks)
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "你好"}],
            "stream": True,
        },
    )

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    assert '"model":"customer-support"' in response.text
    assert "data: [DONE]" in response.text
    assert FakeClient.calls[0]["stream"] is True

    summary = client.get("/usage/summary", headers=jwt_headers(owner))
    assert summary.json()["all_time"]["requests"] == 1
    assert summary.json()["all_time"]["total_tokens"] == 7


def _sample_gateway_citations() -> list[dict]:
    return [
        {
            "index": 1,
            "knowledge_base_id": str(uuid4()),
            "knowledge_base_name": "客服知识库",
            "document_id": str(uuid4()),
            "document_name": "退货政策.md",
            "source_type": "upload",
            "source_url": None,
            "page_number": None,
            "sheet_name": None,
            "slide_number": None,
            "chunk_id": str(uuid4()),
            "chunk_index": 0,
            "score": 0.93,
            "snippet": "商品支持签收后 30 天内退货。",
        }
    ]


def test_chat_completion_injects_retrieved_context_and_returns_citations(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    rag_context = "退货政策：商品支持签收后 30 天内退货。"
    citations = _sample_gateway_citations()
    retrieval_calls: list[dict] = []

    def fake_retrieval(_db, **kwargs):
        retrieval_calls.append(kwargs)
        return rag_context, citations

    monkeypatch.setattr(gateway, "retrieve_persona_context", fake_retrieval)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-rag",
            "object": "chat.completion",
            "created": 1800000000,
            "model": "deepseek-flash",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "支持签收后 30 天内退货。"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "退货期限是多久？"}],
        },
    )

    assert response.status_code == 200, response.text
    assert response.json()["supernova"]["citations"] == citations
    assert retrieval_calls[0]["tenant_id"] == UUID(owner["tenant"]["id"])
    assert retrieval_calls[0]["persona_id"] == UUID(persona["id"])
    assert retrieval_calls[0]["query"] == "退货期限是多久？"
    upstream_messages = FakeClient.calls[0]["json"]["messages"]
    assert rag_context in upstream_messages[0]["content"]
    assert "知识库检索参考资料" in upstream_messages[0]["content"]


def test_section_context_budget_accounts_for_conversation_sender_output_and_vision(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    saved = client.patch(
        "/personas/" + persona["id"],
        headers=jwt_headers(owner),
        json={
            "knowledge_context_mode": "section_window",
            "model_context_window": 1800,
            "knowledge_context_tokens": 4096,
        },
    )
    assert saved.status_code == 200, saved.text
    budgets = []

    def fake_retrieval(_db, *, context_token_budget, **_kwargs):
        budgets.append(context_token_budget)
        return "", []

    monkeypatch.setattr(gateway, "retrieve_persona_context", fake_retrieval)
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-budget",
            "object": "chat.completion",
            "model": "chat",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "收到"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 7, "completion_tokens": 2, "total_tokens": 9},
        }
    )
    question = {"role": "user", "content": "换货条件？"}
    inputs = [
        {"messages": [question], "max_tokens": 64},
        {"messages": [question], "max_tokens": 2000},
        {
            "messages": [question, {"role": "assistant", "content": "您之前咨询过"}, question],
            "user": "fixture-user",
            "sender_profile": {"wxid": "fixture-user", "remark": "买家"},
        },
        {
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "换货条件？"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,aGVsbG8="},
                        },
                    ],
                }
            ]
        },
    ]
    for body in inputs:
        response = client.post(
            "/v1/chat/completions",
            headers={"Authorization": f"Bearer {key}"},
            json={"model": persona["slug"], **body},
        )
        assert response.status_code == 200, response.text
        forwarded = FakeClient.calls[-1]["json"]
        assert budgets[-1] == max(
            0,
            1800
            - gateway._estimate_gateway_input_tokens(forwarded["messages"])
            - forwarded["max_tokens"],
        )
    assert budgets[0] > budgets[1] > budgets[2] > budgets[3] == 0


def test_streaming_chat_completion_attaches_retrieved_citations(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    rag_context = "退货政策：商品支持签收后 30 天内退货。"
    citations = _sample_gateway_citations()
    monkeypatch.setattr(
        gateway,
        "retrieve_persona_context",
        lambda _db, **_kwargs: (rag_context, citations),
    )
    chunks = [
        "data: " + json.dumps(
            {
                "id": "chatcmpl-rag-stream",
                "object": "chat.completion.chunk",
                "created": 1800000000,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"content": "支持签收后 30 天内退货。"},
                        "finish_reason": None,
                    }
                ],
            },
            ensure_ascii=False,
        ),
        "data: " + json.dumps(
            {
                "id": "chatcmpl-rag-stream",
                "object": "chat.completion.chunk",
                "created": 1800000000,
                "model": "deepseek-flash",
                "choices": [],
                "usage": {"prompt_tokens": 30, "completion_tokens": 12, "total_tokens": 42},
            },
            ensure_ascii=False,
        ),
        "data: [DONE]",
    ]
    FakeClient.calls = []
    FakeClient.response = FakeResponse({}, lines=chunks)
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "退货期限是多久？"}],
            "stream": True,
        },
    )

    assert response.status_code == 200, response.text
    assert "data: [DONE]" in response.text
    events = [
        json.loads(line[6:])
        for line in response.text.splitlines()
        if line.startswith("data: ") and line != "data: [DONE]"
    ]
    assert any(
        event.get("supernova", {}).get("citations") == citations
        for event in events
    )
    request_payload = FakeClient.calls[0]["request"]["json"]
    assert rag_context in request_payload["messages"][0]["content"]


def test_chat_completions_url_uses_provider_specific_base_url_rules() -> None:
    assert (
        gateway._chat_completions_url("https://api.deepseek.com", "deepseek")
        == "https://api.deepseek.com/chat/completions"
    )
    assert (
        gateway._chat_completions_url("https://api.deepseek.com/v1", "deepseek")
        == "https://api.deepseek.com/v1/chat/completions"
    )
    assert (
        gateway._chat_completions_url("https://api.example.com", "openai_compatible")
        == "https://api.example.com/v1/chat/completions"
    )
    assert (
        gateway._chat_completions_url("https://api.example.com/v1", "openai_compatible")
        == "https://api.example.com/v1/chat/completions"
    )


def test_gateway_rejects_missing_or_revoked_api_key(client: TestClient) -> None:
    missing = client.get("/v1/models")
    assert missing.status_code == 401
    assert missing.json()["error"]["code"] == "invalid_api_key"

    owner = register(client)
    key_response = client.post(
        "/api-keys",
        headers=jwt_headers(owner),
        json={"name": "To revoke"},
    )
    key_id = key_response.json()["api_key"]["id"]
    secret = key_response.json()["secret"]
    revoked = client.delete(f"/api-keys/{key_id}", headers=jwt_headers(owner))
    assert revoked.status_code == 204

    rejected = client.get("/v1/models", headers={"Authorization": f"Bearer {secret}"})
    assert rejected.status_code == 401
    assert rejected.json()["error"]["code"] == "invalid_api_key"


def test_gateway_cannot_resolve_another_tenants_persona(client: TestClient) -> None:
    owner_a = register(client, "a@example.com")
    owner_b = register(client, "b@example.com")
    provider_a = create_provider(client, owner_a)
    create_persona(client, owner_a, provider_a["id"], "private-persona")
    key_b = create_api_key(client, owner_b)

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key_b}"},
        json={
            "model": "private-persona",
            "messages": [{"role": "user", "content": "尝试越权"}],
        },
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "model_not_found"


def test_gateway_rejects_persona_without_provider(client: TestClient) -> None:
    owner = register(client)
    persona = create_persona(client, owner, None)
    key = create_api_key(client, owner)

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "你好"}],
        },
    )

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "model_provider_not_configured"


def test_gateway_rejects_non_public_provider_address() -> None:
    with pytest.raises(HTTPException) as exc:
        gateway._validate_provider_target("https://192.168.1.20/v1")
    assert exc.value.status_code == 403
    assert exc.value.detail["code"] == "provider_url_not_allowed"


def test_gateway_request_validation_uses_openai_error_shape(client: TestClient) -> None:
    owner = register(client)
    key = create_api_key(client, owner)
    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={"model": "x", "messages": [], "unsupported_field": True},
    )
    assert response.status_code == 422
    assert "error" in response.json()
    assert response.json()["error"]["type"] == "invalid_request_error"


def test_gateway_rejects_provider_redirect_instead_of_following_it(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse({}, status_code=302)
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "你好"}],
        },
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"


def test_platform_model_routes_without_tenant_provider_and_records_source(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    monkeypatch.setattr(gateway, "resolve_platform_api_key", lambda _ref: "sk-platform-secret-123")
    model_id = uuid4()
    now = datetime.now(UTC)
    with app.state.test_session_factory() as seed_db:
        seed_db.add(
            PlatformModel(
                id=model_id,
                code="platform-deepseek",
                display_name="SuperNova DeepSeek",
                provider_type="deepseek",
                upstream_model_name="deepseek-chat",
                base_url="https://api.deepseek.com",
                credential_ref="deepseek-primary",
                enabled=True,
            )
        )
        seed_db.add(
            PlatformModelPrice(
                id=uuid4(),
                platform_model_id=model_id,
                revision=1,
                currency="CNY",
                input_per_million_minor=Decimal("200"),
                output_per_million_minor=Decimal("2000"),
                effective_from=now - timedelta(days=1),
                effective_until=None,
            )
        )
        seed_db.commit()

    created = client.post(
        "/personas",
        headers=jwt_headers(owner),
        json={
            "name": "平台客服",
            "slug": "platform-support",
            "description": "平台模型测试",
            "system_prompt": "你是一名专业客服。",
            "model_source": "platform",
            "platform_model_id": str(model_id),
            "temperature": 0.4,
            "top_p": 0.9,
            "max_tokens": 512,
            "enabled": True,
            "knowledge_base_ids": [],
        },
    )
    assert created.status_code == 201, created.text
    persona = created.json()
    assert persona["model_source"] == "platform"
    assert persona["provider_id"] is None
    assert persona["model_name"] == "deepseek-chat"

    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-platform",
            "object": "chat.completion",
            "created": 1800000000,
            "model": "deepseek-chat",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "平台模型已接通"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "你好"}],
        },
    )
    assert response.status_code == 200, response.text
    call = FakeClient.calls[0]
    assert call["url"] == "https://api.deepseek.com/chat/completions"
    assert call["headers"]["Authorization"] == "Bearer sk-platform-secret-123"
    assert call["json"]["model"] == "deepseek-chat"

    records = client.get("/usage/records", headers=jwt_headers(owner))
    assert records.status_code == 200
    assert records.json()[0]["model_source"] == "platform"
    assert records.json()[0]["platform_model_id"] == str(model_id)


def test_gateway_blocks_new_request_when_api_request_entitlement_exhausted(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    with app.state.test_session_factory() as seed_db:
        entitlement = seed_db.scalar(
            select(BillingPlanEntitlement).where(
                BillingPlanEntitlement.plan_id == app.state.test_billing_plan_id,
                BillingPlanEntitlement.resource_code == "api_requests",
            )
        )
        entitlement.included_units = 1
        seed_db.commit()

    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-quota",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    payload = {
        "model": persona["slug"],
        "messages": [{"role": "user", "content": "hello"}],
    }
    first = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json=payload,
    )
    second = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json=payload,
    )
    assert first.status_code == 200, first.text
    assert second.status_code == 429
    assert second.json()["error"]["code"] == "quota_exceeded"
    assert len(FakeClient.calls) == 1


def test_persona_can_switch_between_platform_and_byok_without_cross_source_references(
    client: TestClient,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    model_id = uuid4()
    now = datetime.now(UTC)
    with app.state.test_session_factory() as seed_db:
        seed_db.add(
            PlatformModel(
                id=model_id,
                code="switch-model",
                display_name="Switch Model",
                provider_type="deepseek",
                upstream_model_name="deepseek-chat",
                base_url="https://api.deepseek.com",
                credential_ref="deepseek-primary",
                enabled=True,
            )
        )
        seed_db.add(
            PlatformModelPrice(
                id=uuid4(),
                platform_model_id=model_id,
                revision=1,
                currency="CNY",
                input_per_million_minor=Decimal("200"),
                output_per_million_minor=Decimal("2000"),
                effective_from=now - timedelta(days=1),
                effective_until=None,
            )
        )
        seed_db.commit()

    switched_to_platform = client.patch(
        f"/personas/{persona['id']}",
        headers=jwt_headers(owner),
        json={
            "model_source": "platform",
            "platform_model_id": str(model_id),
            "provider_id": None,
        },
    )
    assert switched_to_platform.status_code == 200, switched_to_platform.text
    platform_persona = switched_to_platform.json()
    assert platform_persona["model_source"] == "platform"
    assert platform_persona["provider_id"] is None
    assert platform_persona["platform_model_id"] == str(model_id)
    assert platform_persona["model_name"] == "deepseek-chat"

    switched_to_byok = client.patch(
        f"/personas/{persona['id']}",
        headers=jwt_headers(owner),
        json={
            "model_source": "byok",
            "provider_id": provider["id"],
            "platform_model_id": None,
            "model_name": "deepseek-flash",
        },
    )
    assert switched_to_byok.status_code == 200, switched_to_byok.text
    byok_persona = switched_to_byok.json()
    assert byok_persona["model_source"] == "byok"
    assert byok_persona["provider_id"] == provider["id"]
    assert byok_persona["platform_model_id"] is None
    assert byok_persona["model_name"] == "deepseek-flash"


def test_new_tenant_requires_subscription_for_byok_calls(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-no-subscription",
            "object": "chat.completion",
            "choices": [],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)

    with app.state.test_session_factory() as seed_db:
        seed_db.query(TenantSubscription).filter(
            TenantSubscription.tenant_id == UUID(owner["tenant"]["id"])
        ).delete()
        seed_db.commit()

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "hello"}],
        },
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "subscription_required"
    assert FakeClient.calls == []


def test_old_rollout_setting_cannot_bypass_subscription(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-pre-subscription-byok",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "BYOK pre-subscription ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    monkeypatch.setattr(
        gateway,
        "get_settings",
        lambda: Settings(billing_subscription_enforcement_enabled=False),
    )

    with app.state.test_session_factory() as seed_db:
        seed_db.query(TenantSubscription).filter(
            TenantSubscription.tenant_id == UUID(owner["tenant"]["id"])
        ).delete()
        seed_db.commit()

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "hello"}],
        },
    )

    assert response.status_code == 403
    assert response.json()["error"]["code"] == "subscription_required"
    assert not FakeClient.calls


def test_v1_models_hides_personas_without_subscription(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    monkeypatch.setattr(
        gateway,
        "get_settings",
        lambda: Settings(billing_subscription_enforcement_enabled=False),
    )

    with app.state.test_session_factory() as seed_db:
        seed_db.query(TenantSubscription).filter(
            TenantSubscription.tenant_id == UUID(owner["tenant"]["id"])
        ).delete()
        seed_db.commit()

    response = client.get(
        "/v1/models",
        headers={"Authorization": f"Bearer {key}"},
    )

    assert response.status_code == 200, response.text
    assert persona["slug"] not in [item["id"] for item in response.json()["data"]]

def test_historical_tenant_without_policy_requires_membership(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-legacy",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "legacy ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)

    from app.models.billing import TenantBillingPolicy

    with app.state.test_session_factory() as seed_db:
        seed_db.query(TenantSubscription).filter(
            TenantSubscription.tenant_id == UUID(owner["tenant"]["id"])
        ).delete()
        seed_db.query(TenantBillingPolicy).filter(
            TenantBillingPolicy.tenant_id == UUID(owner["tenant"]["id"])
        ).delete()
        seed_db.commit()

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "hello"}],
        },
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "subscription_required"
    assert not FakeClient.calls


def test_idempotency_key_replays_success_without_second_provider_call(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-idempotent",
            "object": "chat.completion",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "只调用一次"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    headers = {
        "Authorization": f"Bearer {key}",
        "Idempotency-Key": "support-ticket-2026-0001",
    }
    payload = {
        "model": persona["slug"],
        "messages": [{"role": "user", "content": "请回复"}],
    }

    first = client.post("/v1/chat/completions", headers=headers, json=payload)
    second = client.post("/v1/chat/completions", headers=headers, json=payload)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json() == first.json()
    assert len(FakeClient.calls) == 1

    with app.state.test_session_factory() as db:
        reservation = db.scalar(
            select(BillingReservation).where(
                BillingReservation.tenant_id == UUID(owner["tenant"]["id"]),
                BillingReservation.event_key == "support-ticket-2026-0001",
            )
        )
        assert reservation is not None
        assert reservation.state == "settled"
        assert reservation.response_json == first.json()
        assert db.scalar(
            select(func.count(UsageRecord.id)).where(
                UsageRecord.tenant_id == UUID(owner["tenant"]["id"])
            )
        ) == 1
        assert db.scalar(
            select(func.count(BillingUsageEvent.id)).where(
                BillingUsageEvent.reservation_id == reservation.id
            )
        ) == 3


def test_idempotency_key_cannot_be_reused_for_different_payload(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-idempotency-conflict",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    headers = {
        "Authorization": f"Bearer {key}",
        "Idempotency-Key": "same-key-different-body",
    }
    first = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": persona["slug"], "messages": [{"role": "user", "content": "first"}]},
    )
    other_key = create_api_key(client, owner)
    cross_key = client.post(
        "/v1/chat/completions",
        headers={
            "Authorization": f"Bearer {other_key}",
            "Idempotency-Key": "same-key-different-body",
        },
        json={"model": persona["slug"], "messages": [{"role": "user", "content": "first"}]},
    )
    second = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={"model": persona["slug"], "messages": [{"role": "user", "content": "second"}]},
    )

    assert first.status_code == 200
    assert cross_key.status_code == 409
    assert cross_key.json()["error"]["code"] == "idempotency_key_conflict"
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "idempotency_key_conflict"
    assert len(FakeClient.calls) == 1


def test_held_request_reservation_blocks_quota_overbooking(client: TestClient) -> None:
    owner = register(client)
    tenant_id = UUID(owner["tenant"]["id"])
    with app.state.test_session_factory() as db:
        entitlement = db.scalar(
            select(BillingPlanEntitlement).where(
                BillingPlanEntitlement.plan_id == app.state.test_billing_plan_id,
                BillingPlanEntitlement.resource_code == "api_requests",
            )
        )
        entitlement.included_units = 1
        entitlement.hard_limit_units = 1
        db.commit()

    request_hash = hashlib.sha256(b"pending request").hexdigest()
    with app.state.test_session_factory() as db:
        first = reserve_gateway_request(
            db,
            tenant_id=tenant_id,
            idempotency_key="pending-request-1",
            request_hash=request_hash,
            model_source="byok",
            input_token_reservation=0,
            output_token_reservation=0,
            price_version_id=None,
        )
    assert first.reservation_id is not None

    with app.state.test_session_factory() as db:
        with pytest.raises(HTTPException) as exc:
            reserve_gateway_request(
                db,
                tenant_id=tenant_id,
                idempotency_key="pending-request-2",
                request_hash=hashlib.sha256(b"another request").hexdigest(),
                model_source="byok",
                input_token_reservation=0,
                output_token_reservation=0,
                price_version_id=None,
            )
    assert exc.value.status_code == 429
    assert exc.value.detail["code"] == "quota_exceeded"

    snapshot = client.get("/billing/entitlements", headers=jwt_headers(owner))
    api_quota = next(
        item for item in snapshot.json()["resources"]
        if item["resource_code"] == "api_requests"
    )
    assert api_quota["reserved_units"] == 1
    assert api_quota["remaining_units"] == 0


def test_platform_usage_creates_shadow_ratings_and_balanced_ledger(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    monkeypatch.setattr(
        gateway,
        "resolve_platform_api_key",
        lambda _ref: "sk-platform-shadow-test",
    )
    model_id = uuid4()
    now = datetime.now(UTC)
    with app.state.test_session_factory() as db:
        db.add(
            PlatformModel(
                id=model_id,
                code="shadow-ledger-model",
                display_name="Shadow Ledger Model",
                provider_type="deepseek",
                upstream_model_name="deepseek-chat",
                base_url="https://api.deepseek.com",
                credential_ref="shadow-test",
                enabled=True,
            )
        )
        db.add(
            PlatformModelPrice(
                id=uuid4(),
                platform_model_id=model_id,
                revision=1,
                currency="CNY",
                input_per_million_minor=Decimal("200000000"),
                output_per_million_minor=Decimal("200000000"),
                effective_from=now - timedelta(minutes=1),
                effective_until=None,
            )
        )
        db.commit()

    created = client.post(
        "/personas",
        headers=jwt_headers(owner),
        json={
            "name": "影子计价测试",
            "slug": "shadow-ledger",
            "description": "测试影子账本",
            "system_prompt": "你是测试助手。",
            "model_source": "platform",
            "platform_model_id": str(model_id),
            "temperature": 0.4,
            "top_p": 0.9,
            "max_tokens": 1024,
            "enabled": True,
            "knowledge_base_ids": [],
        },
    )
    assert created.status_code == 201, created.text
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-shadow-ledger",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "shadow rated"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 12,
                "completion_tokens": 8,
                "total_tokens": 20,
            },
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": "shadow-ledger",
            "messages": [{"role": "user", "content": "计算影子账单"}],
        },
    )
    assert response.status_code == 200, response.text

    summary = client.get("/billing/usage", headers=jwt_headers(owner))
    assert summary.status_code == 200, summary.text
    assert summary.json()["shadow_rated_items"] == 2
    assert summary.json()["minor_unit_exponent"] == 2
    assert Decimal(str(summary.json()["estimated_amount_minor"])) > Decimal("3000")
    ledger_response = client.get("/billing/ledger", headers=jwt_headers(owner))
    assert ledger_response.status_code == 200, ledger_response.text
    assert len(ledger_response.json()) == 2
    assert all(
        sum(posting["amount_minor"] for posting in entry["postings"]) == 0
        for entry in ledger_response.json()
    )

    with app.state.test_session_factory() as db:
        rated = db.scalars(
            select(BillingRatedItem)
            .join(BillingUsageEvent, BillingUsageEvent.id == BillingRatedItem.usage_event_id)
            .where(
                BillingUsageEvent.tenant_id == UUID(owner["tenant"]["id"]),
                BillingRatedItem.state == "shadow",
            )
        ).all()
        assert len(rated) == 2
        assert sum(item.amount_minor_decimal for item in rated) > Decimal("3000")
        transactions = db.scalars(
            select(BillingLedgerTransaction).where(
                BillingLedgerTransaction.mode == "shadow"
            )
        ).all()
        assert len(transactions) == 2
        for transaction in transactions:
            postings = db.scalars(
                select(BillingLedgerPosting).where(
                    BillingLedgerPosting.transaction_id == transaction.id
                )
            ).all()
            assert len(postings) == 2
            assert sum(item.amount_minor for item in postings) == 0
        assert db.scalar(
            select(func.count(BillingAuditEvent.id)).where(
                BillingAuditEvent.tenant_id == UUID(owner["tenant"]["id"]),
                BillingAuditEvent.action == "reservation_overrun",
            )
        ) == 0
        reconciliation = run_billing_reconciliation(
            db,
            actor_user_id=UUID(owner["user"]["id"]),
            period_start=now - timedelta(days=1),
            period_end=now + timedelta(days=1),
        )
        assert reconciliation.status == "completed"
        assert reconciliation.report_json["unbalanced_transactions"] == []
        assert reconciliation.report_json["rated_ledger_mismatch_minor_by_currency"] == {}


def test_missing_platform_usage_keeps_token_reservation_unknown_and_never_estimates_tokens(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    monkeypatch.setattr(
        gateway,
        "resolve_platform_api_key",
        lambda _ref: "sk-platform-unknown-test",
    )
    model_id = uuid4()
    now = datetime.now(UTC)
    with app.state.test_session_factory() as db:
        db.add(
            PlatformModel(
                id=model_id,
                code="unknown-usage-model",
                display_name="Unknown Usage Model",
                provider_type="deepseek",
                upstream_model_name="deepseek-chat",
                base_url="https://api.deepseek.com",
                credential_ref="unknown-test",
                enabled=True,
            )
        )
        db.add(
            PlatformModelPrice(
                id=uuid4(),
                platform_model_id=model_id,
                revision=1,
                currency="CNY",
                input_per_million_minor=Decimal("200"),
                output_per_million_minor=Decimal("2000"),
                effective_from=now - timedelta(minutes=1),
                effective_until=None,
            )
        )
        db.commit()
    created = client.post(
        "/personas",
        headers=jwt_headers(owner),
        json={
            "name": "未知用量测试",
            "slug": "unknown-usage",
            "description": "测试未知 usage",
            "system_prompt": "你是测试助手。",
            "model_source": "platform",
            "platform_model_id": str(model_id),
            "temperature": 0.4,
            "top_p": 0.9,
            "max_tokens": 256,
            "enabled": True,
            "knowledge_base_ids": [],
        },
    )
    assert created.status_code == 201, created.text
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-no-usage",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "usage unavailable"},
                    "finish_reason": "stop",
                }
            ],
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    headers = {
        "Authorization": f"Bearer {key}",
        "Idempotency-Key": "unknown-usage-request",
    }
    payload = {
        "model": "unknown-usage",
        "messages": [{"role": "user", "content": "不允许猜 Token"}],
    }
    first = client.post("/v1/chat/completions", headers=headers, json=payload)
    second = client.post("/v1/chat/completions", headers=headers, json=payload)
    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json() == first.json()
    assert len(FakeClient.calls) == 1

    with app.state.test_session_factory() as db:
        reservation = db.scalar(
            select(BillingReservation).where(
                BillingReservation.tenant_id == UUID(owner["tenant"]["id"]),
                BillingReservation.event_key == "unknown-usage-request",
            )
        )
        assert reservation is not None
        assert reservation.state == "unknown"
        items = {
            item.resource_code: item
            for item in db.scalars(
                select(BillingReservationItem).where(
                    BillingReservationItem.reservation_id == reservation.id
                )
            ).all()
        }
        assert items["platform_input_tokens"].state == "unknown"
        assert items["platform_output_tokens"].state == "unknown"
        events = db.scalars(
            select(BillingUsageEvent).where(
                BillingUsageEvent.reservation_id == reservation.id
            )
        ).all()
        assert {item.resource_code for item in events} == {
            "api_requests",
            "platform_model_requests",
        }

        settle_unknown_reservation_with_usage(
            db,
            reservation_id=reservation.id,
            actor_user_id=UUID(owner["user"]["id"]),
            prompt_tokens=5,
            completion_tokens=3,
            reason="从上游供应商账单核实了本次 Token 用量",
        )
        db.refresh(reservation)
        assert reservation.state == "settled"
        assert items["platform_input_tokens"].state == "settled"
        assert items["platform_input_tokens"].consumed_units == 5
        assert items["platform_output_tokens"].state == "settled"
        assert items["platform_output_tokens"].consumed_units == 3
        assert db.scalar(
            select(func.count(BillingRatedItem.id))
            .join(
                BillingUsageEvent,
                BillingUsageEvent.id == BillingRatedItem.usage_event_id,
            )
            .where(
                BillingUsageEvent.reservation_id == reservation.id,
                BillingRatedItem.state == "shadow",
            )
        ) == 2
        assert db.scalar(
            select(func.count(BillingAuditEvent.id)).where(
                BillingAuditEvent.tenant_id == UUID(owner["tenant"]["id"]),
                BillingAuditEvent.action == "manual_usage_settlement",
                BillingAuditEvent.subject_id == str(reservation.id),
            )
        ) == 1

def test_group_chat_session_id_is_not_the_sender_wxid(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-group",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "收到"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 10},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "今天下午三点开会"}],
            "user": "123456789@chatroom",
            "account_wxid": "wxid_logged_in",
            "speaker": "wxid_group_member",
            "sender_profile": {
                "wxid": "wxid_group_member",
                "nickname": "李四",
                "remark": "",
                "labels": [],
            },
            "stream": False,
        },
    )

    assert response.status_code == 200, response.text
    upstream = FakeClient.calls[0]["json"]
    assert upstream["messages"][-1]["content"] == "今天下午三点开会"
    system_content = upstream["messages"][0]["content"]
    assert '"nickname":"李四"' in system_content
    assert "123456789@chatroom" not in system_content
    assert "wxid_logged_in" not in system_content
    assert "wxid_group_member" not in system_content
    assert "user" not in upstream
    assert "account_wxid" not in upstream
    assert "speaker" not in upstream


def test_wechat_identity_metadata_requires_a_session_user(client: TestClient) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": "你好"}],
            "account_wxid": "wxid_logged_in",
        },
    )

    assert response.status_code == 422


def test_multimodal_image_content_is_forwarded_and_text_is_used_for_rag(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-image",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "这是一张图片"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4, "total_tokens": 16},
        }
    )
    retrieval_calls: list[str] = []

    def fake_retrieve(_db, *, tenant_id, persona_id, query):
        retrieval_calls.append(query)
        return "", []

    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    monkeypatch.setattr(gateway, "retrieve_persona_context", fake_retrieve)

    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "user": "wxid_sender",
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "请看一下这张图片"},
                        {
                            "type": "image_url",
                            "image_url": {"url": "data:image/png;base64,aGVsbG8="},
                        },
                    ],
                }
            ],
            "stream": False,
        },
    )

    assert response.status_code == 200, response.text
    upstream_content = FakeClient.calls[0]["json"]["messages"][-1]["content"]
    assert upstream_content[0] == {"type": "text", "text": "请看一下这张图片"}
    assert upstream_content[1]["type"] == "image_url"
    assert upstream_content[1]["image_url"]["url"] == "data:image/png;base64,aGVsbG8="
    assert retrieval_calls == ["请看一下这张图片"]


def test_multimodal_rejects_more_than_one_image_in_a_message(client: TestClient) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    image = {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}}
    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "messages": [{"role": "user", "content": [image, image]}],
        },
    )

    assert response.status_code == 422


def test_sender_profile_uses_documented_utf16_limits_and_removes_controls(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-profile",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "user": "wxid_sender",
            "sender_profile": {
                "wxid": "wxid_sender",
                "nickname": "张三\u0000",
                "remark": "",
                "labels": ["意向客户", "意向客户", "已成交\n"],
            },
            "messages": [{"role": "user", "content": "你好"}],
        },
    )

    assert response.status_code == 200, response.text
    system_content = FakeClient.calls[0]["json"]["messages"][0]["content"]
    assert '"nickname":"张三"' in system_content
    assert '"labels":["意向客户","已成交"]' in system_content
    assert chr(0) not in system_content

def test_group_session_idempotency_is_scoped_by_logged_in_account(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    FakeClient.calls = []
    FakeClient.response = FakeResponse(
        {
            "id": "chatcmpl-account-scope",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "ok"},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
        }
    )
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    headers = {
        "Authorization": f"Bearer {key}",
        "Idempotency-Key": "same-group-message",
    }
    common = {
        "model": persona["slug"],
        "messages": [{"role": "user", "content": "群里你好"}],
        "user": "123456789@chatroom",
    }
    first = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={**common, "account_wxid": "wxid_account_a"},
    )
    second = client.post(
        "/v1/chat/completions",
        headers=headers,
        json={**common, "account_wxid": "wxid_account_b"},
    )

    assert first.status_code == 200, first.text
    assert second.status_code == 409
    assert second.json()["error"]["code"] == "idempotency_key_conflict"
    assert len(FakeClient.calls) == 1


def test_sender_profile_rejects_nickname_over_256_utf16_units(client: TestClient) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "user": "wxid_sender",
            "sender_profile": {
                "wxid": "wxid_sender",
                "nickname": "😀" * 129,
                "remark": "",
                "labels": [],
            },
            "messages": [{"role": "user", "content": "你好"}],
        },
    )

    assert response.status_code == 422


def test_sender_profile_does_not_accept_avatar_url(client: TestClient) -> None:
    owner = register(client)
    provider = create_provider(client, owner)
    persona = create_persona(client, owner, provider["id"])
    key = create_api_key(client, owner)
    response = client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": persona["slug"],
            "user": "wxid_sender",
            "sender_profile": {
                "wxid": "wxid_sender",
                "nickname": "张三",
                "remark": "张总",
                "labels": [],
                "avatar_url": "https://example.com/avatar.png",
            },
            "messages": [{"role": "user", "content": "你好"}],
        },
    )

    assert response.status_code == 422

class FakeAudioClient:
    calls: list[dict] = []
    response: FakeResponse | None = None

    def __init__(self, **_kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return None

    def post(self, url: str, headers: dict, files: dict, data: dict):
        self.calls.append(
            {"url": url, "headers": headers, "files": files, "data": data}
        )
        assert self.response is not None
        return self.response


def _sample_silk_audio() -> bytes:
    pcm_input = io.BytesIO(b"\x00\x10" * 960)
    silk_output = io.BytesIO()
    pysilk.encode(pcm_input, silk_output, 24000, 24000, tencent=True)
    return silk_output.getvalue()


def test_silk_decoder_converts_tencent_prefixed_voice_to_wav() -> None:
    silk_bytes = _sample_silk_audio()

    assert silk_bytes.startswith(b"\x02#!SILK_V3")
    wav_bytes = decode_silk_to_wav(silk_bytes)

    assert wav_bytes.startswith(b"RIFF")
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav_file:
        assert wav_file.getnchannels() == 1
        assert wav_file.getsampwidth() == 2
        assert wav_file.getframerate() == 24000
        assert wav_file.getnframes() > 0


def test_silk_decoder_rejects_invalid_stream_and_bounds_decoded_pcm() -> None:
    with pytest.raises(InvalidSilkAudioError):
        decode_silk_to_wav(b"not-a-silk-file")

    with pytest.raises(DecodedAudioTooLargeError):
        decode_silk_to_wav(_sample_silk_audio(), max_pcm_bytes=2)


def _configure_audio_transcription(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace

    monkeypatch.setattr(
        gateway,
        "get_settings",
        lambda: SimpleNamespace(
            audio_transcription_base_url="https://speech.example.com/v1",
            audio_transcription_model="whisper-silk-v1",
            audio_transcription_credential_ref="platform-speech",
            audio_transcription_max_file_bytes=25 * 1024 * 1024,
            audio_transcription_timeout_seconds=120.0,
            audio_transcription_sample_rate=24000,
            audio_transcription_max_decoded_bytes=64 * 1024 * 1024,
            billing_subscription_enforcement_enabled=True,
        ),
    )
    monkeypatch.setattr(
        gateway,
        "resolve_platform_api_key",
        lambda credential_ref: (
            "sk-platform-speech-secret"
            if credential_ref == "platform-speech"
            else None
        ),
    )
    monkeypatch.setattr(gateway, "_validate_provider_target", lambda _url: None)
    monkeypatch.setattr(gateway.httpx, "Client", FakeAudioClient)


def test_audio_transcription_uses_platform_proxy_and_records_usage(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    key = create_api_key(client, owner)
    _configure_audio_transcription(monkeypatch)
    FakeAudioClient.calls = []
    FakeAudioClient.response = FakeResponse({"text": "今天下午三点开会"})

    response = client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        files={"file": ("message.silk", _sample_silk_audio(), "audio/silk")},
        data={"model": "whisper-silk-v1"},
    )

    assert response.status_code == 200, response.text
    assert response.json() == {"text": "今天下午三点开会"}
    call = FakeAudioClient.calls[0]
    assert call["url"] == "https://speech.example.com/v1/audio/transcriptions"
    assert call["headers"]["Authorization"] == "Bearer sk-platform-speech-secret"
    assert call["headers"]["Authorization"] != f"Bearer {key}"
    assert call["files"]["file"][0] == "message.wav"
    assert call["files"]["file"][1].startswith(b"RIFF")
    assert call["files"]["file"][2] == "audio/wav"
    with wave.open(io.BytesIO(call["files"]["file"][1]), "rb") as wav_file:
        assert wav_file.getnchannels() == 1
        assert wav_file.getsampwidth() == 2
        assert wav_file.getframerate() == 24000
    assert call["data"] == {"model": "whisper-silk-v1"}
    with app.state.test_session_factory() as db:
        record = db.scalar(
            select(UsageRecord).where(UsageRecord.request_type == "audio_transcription")
        )
        assert record is not None
        assert record.status == "succeeded"
        assert record.model_source == "platform"
        assert record.model_name == "whisper-silk-v1"
        assert record.prompt_tokens is None
        assert record.total_tokens is None
        events = db.scalars(
            select(BillingUsageEvent).where(
                BillingUsageEvent.source_usage_record_id == record.id
            )
        ).all()
        assert {event.resource_code for event in events} == {
            "api_requests",
            "platform_model_requests",
        }


def test_audio_transcription_idempotency_replays_without_second_upstream_call(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    key = create_api_key(client, owner)
    _configure_audio_transcription(monkeypatch)
    FakeAudioClient.calls = []
    FakeAudioClient.response = FakeResponse({"text": "已转写"})
    headers = {
        "Authorization": f"Bearer {key}",
        "Idempotency-Key": "audio-message-001",
    }
    payload = {
        "files": {"file": ("message.silk", _sample_silk_audio(), "audio/silk")},
        "data": {"model": "whisper-silk-v1"},
    }

    first = client.post("/v1/audio/transcriptions", headers=headers, **payload)
    second = client.post("/v1/audio/transcriptions", headers=headers, **payload)

    assert first.status_code == 200, first.text
    assert second.status_code == 200, second.text
    assert second.json() == {"text": "已转写"}
    assert len(FakeAudioClient.calls) == 1


def test_audio_transcription_requires_platform_configuration(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    key = create_api_key(client, owner)
    from types import SimpleNamespace

    monkeypatch.setattr(
        gateway,
        "get_settings",
        lambda: SimpleNamespace(
            audio_transcription_base_url=None,
            audio_transcription_model=None,
            audio_transcription_credential_ref=None,
            audio_transcription_max_file_bytes=25 * 1024 * 1024,
            audio_transcription_timeout_seconds=120.0,
            billing_subscription_enforcement_enabled=True,
        ),
    )
    response = client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        files={"file": ("message.silk", b"silk", "audio/silk")},
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "audio_transcription_not_configured"


def test_audio_transcription_rejects_non_silk_and_unconfigured_model(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    key = create_api_key(client, owner)
    _configure_audio_transcription(monkeypatch)
    FakeAudioClient.calls = []

    wrong_type = client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        files={"file": ("message.mp3", b"audio", "audio/mpeg")},
    )
    wrong_model = client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        files={"file": ("message.silk", b"silk", "audio/silk")},
        data={"model": "another-model"},
    )

    assert wrong_type.status_code == 415
    assert wrong_type.json()["error"]["code"] == "unsupported_audio_format"
    assert wrong_model.status_code == 422
    assert wrong_model.json()["error"]["code"] == "audio_transcription_model_not_allowed"
    assert FakeAudioClient.calls == []


def test_audio_transcription_rejects_empty_and_oversized_files(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    key = create_api_key(client, owner)
    _configure_audio_transcription(monkeypatch)

    empty = client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        files={"file": ("message.silk", b"", "audio/silk")},
    )

    from types import SimpleNamespace

    monkeypatch.setattr(
        gateway,
        "get_settings",
        lambda: SimpleNamespace(
            audio_transcription_base_url="https://speech.example.com/v1",
            audio_transcription_model="whisper-silk-v1",
            audio_transcription_credential_ref="platform-speech",
            audio_transcription_max_file_bytes=4,
            audio_transcription_timeout_seconds=120.0,
            billing_subscription_enforcement_enabled=True,
        ),
    )
    oversized = client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        files={"file": ("message.silk", b"12345", "audio/silk")},
    )

    assert empty.status_code == 422
    assert empty.json()["error"]["code"] == "empty_audio_file"
    assert oversized.status_code == 413
    assert oversized.json()["error"]["code"] == "audio_file_too_large"


def test_audio_transcription_rejects_invalid_upstream_text(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    key = create_api_key(client, owner)
    _configure_audio_transcription(monkeypatch)
    FakeAudioClient.calls = []
    FakeAudioClient.response = FakeResponse({"text": "   "})

    response = client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        files={"file": ("message.silk", _sample_silk_audio(), "audio/silk")},
    )

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "invalid_transcription_response"

def test_audio_transcription_rejects_invalid_silk_before_upstream_call(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = register(client)
    key = create_api_key(client, owner)
    _configure_audio_transcription(monkeypatch)
    FakeAudioClient.calls = []

    response = client.post(
        "/v1/audio/transcriptions",
        headers={"Authorization": f"Bearer {key}"},
        files={"file": ("message.silk", b"not-a-silk-stream", "audio/silk")},
    )

    assert response.status_code == 422
    assert response.json()["error"]["code"] == "invalid_silk_audio"
    assert FakeAudioClient.calls == []



def test_runtime_gateway_meters_two_bots_and_replays_after_rotation(
    client: TestClient, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import get_settings
    from app.models.bot_runtime import BotInstance, BotRuntimeCredential
    from app.runtime.security import issue_runtime_token

    monkeypatch.setattr(get_settings(), "runtime_jwt_secret", "runtime-test-secret-" * 3)
    monkeypatch.setattr(gateway, "resolve_platform_api_key", lambda ref: "platform-test-secret")
    owners = [register(client, f"runtime-{i}@example.com") for i in range(2)]
    provider = create_provider(client, owners[1])
    byok = create_persona(client, owners[1], provider["id"], slug="shared-persona")
    model_id = uuid4()
    with app.state.test_session_factory() as db:
        db.add(PlatformModel(
            id=model_id, code="runtime-pool", display_name="Runtime test pool",
            provider_type="deepseek", upstream_model_name="platform-chat",
            base_url="https://api.deepseek.com", credential_ref="test-pool", enabled=True,
        ))
        db.flush()
        db.add(PlatformModelPrice(
            platform_model_id=model_id, revision=1, currency="CNY",
            input_per_million_minor=200, output_per_million_minor=2000,
            effective_from=datetime.now(UTC) - timedelta(days=1),
        ))
        db.commit()
    platform = client.post("/personas", headers=jwt_headers(owners[0]), json={
        "name": "Platform", "slug": "shared-persona", "system_prompt": "Platform persona.",
        "model_source": "platform", "platform_model_id": str(model_id), "enabled": True,
    })
    assert platform.status_code == 201, platform.text
    personas = [platform.json(), byok]

    retrievals = []

    def retrieve(db, *, tenant_id, persona_id, query):
        retrievals.append((str(tenant_id), str(persona_id)))
        return "Bound evidence.", [{"knowledge_base_id": str(persona_id)}]

    monkeypatch.setattr(gateway, "retrieve_persona_context", retrieve)
    FakeClient.calls = []
    FakeClient.response = FakeResponse({
        "choices": [{"message": {"role": "assistant", "content": "ok"}}],
        "usage": {"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    })
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    url = "/internal/runtime/v1/chat/completions"
    body = {"model": "ignored", "messages": [{"role": "user", "content": "What is the policy?"}]}
    request_key = str(uuid4())  # Both tenants can use the same key independently.
    for i, (owner, persona) in enumerate(zip(owners, personas, strict=True)):
        created = client.post("/bot-instances", headers=jwt_headers(owner), json={
            "name": "Runtime test", "persona_id": persona["id"],
        })
        assert created.status_code == 201, created.text
        bot_id = UUID(created.json()["id"])
        with app.state.test_session_factory() as db:
            bot = db.get(BotInstance, bot_id)
            bot.desired_state = bot.actual_state = "running"
            token = issue_runtime_token(db, bot, "chat.completions")
            db.commit()
        runtime_headers = {"Authorization": f"Bearer {token}", "Idempotency-Key": request_key}
        reply = client.post(url, headers=runtime_headers, json=body)
        assert reply.status_code == 200, reply.text
        assert reply.json()["supernova"]["citations"] == [{"knowledge_base_id": persona["id"]}]
        call = FakeClient.calls[-1]
        assert persona["system_prompt"] in call["json"]["messages"][0]["content"]
        assert call["headers"]["Authorization"] == (
            "Bearer platform-test-secret" if i == 0 else "Bearer sk-provider-secret-1234"
        )
        with app.state.test_session_factory() as db:
            old = db.scalar(select(BotRuntimeCredential).where(
                BotRuntimeCredential.bot_instance_id == bot_id,
            ))
            old.revoked_at = datetime.now(UTC)
            rotated = issue_runtime_token(db, db.get(BotInstance, bot_id), "chat.completions")
            db.commit()
        assert client.post(url, headers=runtime_headers, json=body).status_code == 401
        runtime_headers["Authorization"] = f"Bearer {rotated}"
        replay = client.post(url, headers=runtime_headers, json=body)
        assert replay.status_code == 200 and replay.json() == reply.json()
        assert len(FakeClient.calls) == i + 1
        assert retrievals[-1] == (owner["tenant"]["id"], persona["id"])
        records = client.get("/usage/records", headers=jwt_headers(owner)).json()
        assert len(records) == 1
        assert records[0]["tenant_id"] == owner["tenant"]["id"]
        assert records[0]["bot_instance_id"] == str(bot_id)
        assert records[0]["model_source"] == persona["model_source"]
        assert records[0]["request_id"] == reply.headers["x-request-id"]
        with app.state.test_session_factory() as db:
            events = db.scalars(select(BillingUsageEvent).where(
                BillingUsageEvent.source_usage_record_id == UUID(records[0]["id"])
            )).all()
            resource_codes = {event.resource_code for event in events}
            assert "api_requests" in resource_codes
            assert ("platform_input_tokens" in resource_codes) == (i == 0)
        deletion = client.delete(f"/bot-instances/{bot_id}", headers=jwt_headers(owner))
        assert deletion.status_code == 202
        assert client.post(url, headers=runtime_headers, json=body).status_code == 401
        with app.state.test_session_factory() as db:
            db.delete(db.get(BotInstance, bot_id))
            db.commit()
        assert client.post(url, headers=runtime_headers, json=body).status_code == 401
        historical = client.get("/usage/records", headers=jwt_headers(owner)).json()
        assert historical[0]["bot_instance_id"] == str(bot_id)
    assert len(retrievals) == len(FakeClient.calls) == 2


def test_trial_token_limit_replay_and_expired_key(client, monkeypatch):
    owner = register(client)
    provider = create_provider(client, owner)
    key = create_api_key(client, owner)
    tenant = UUID(owner["tenant"]["id"])
    with app.state.test_session_factory() as db:
        term = db.scalar(select(TenantSubscription).where(TenantSubscription.tenant_id == tenant))
        tier = db.get(BillingPlan, term.plan_id)
        tier.admin_only, tier.billing_interval, term.status = True, "day", "trialing"
        for code, cap in [("persona_slots", 1), ("trial_tokens", 30000)]:
            db.add(BillingPlanEntitlement(plan_id=tier.id, resource_code=code, unit="个",
                                          included_units=cap, hard_limit_units=cap,
                                          overage_rate_minor_per_unit=0))
        db.commit()
        term_id = term.id
    persona = create_persona(client, owner, provider["id"])
    other = {"slug": "two", "name": "助手二", "provider_id": provider["id"],
             "system_prompt": "reply", "model_name": "test"}
    assert client.post("/personas", headers=jwt_headers(owner), json=other).status_code == 409
    FakeClient.calls = []
    FakeClient.response = FakeResponse({"choices": [{"message": {"content": "ok"}}],
                                        "usage": {"prompt_tokens": 2, "completion_tokens": 1}})
    monkeypatch.setattr(gateway.httpx, "Client", FakeClient)
    payload = {"model": persona["slug"], "messages": [{"role": "user", "content": "hello"}]}
    def chat(event):
        return client.post("/v1/chat/completions", json=payload,
                           headers={"Authorization": f"Bearer {key}", "Idempotency-Key": event})
    for turn in range(31):
        result = chat(f"turn-{turn}")
        assert result.status_code == 200, result.text
    assert chat("turn-29").status_code == 200
    assert len(FakeClient.calls) == 31
    resources = client.get("/billing/entitlements", headers=jwt_headers(owner)).json()["resources"]
    assert next(r for r in resources if r["resource_code"] == "trial_tokens")["used_units"] == 93
    # Provider-reported input and output consume the pool, even above the estimate.
    FakeClient.response = FakeResponse({
        "choices": [{"message": {"content": "ok"}}],
        "usage": {"prompt_tokens": 29000, "completion_tokens": 907},
    })
    assert chat("long-response").status_code == 200
    assert chat("quota-spent").status_code == 429
    with app.state.test_session_factory() as db:
        term = db.get(TenantSubscription, term_id)
        term.current_period_start = datetime.now(UTC) - timedelta(days=2)
        term.current_period_end = datetime.now(UTC) - timedelta(days=1)
        db.commit()
    assert chat("turn-29").status_code == 403
    assert chat("fresh").status_code == 403
    assert client.post("/personas", headers=jwt_headers(owner), json=other).status_code == 403
    assert len(FakeClient.calls) == 32
