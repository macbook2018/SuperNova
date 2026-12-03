from collections.abc import Generator
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from app.api import runtime_internal
from app.core.config import get_settings
from app.db.base import Base
from app.db.session import get_db
from app.main import app
from app.models.bot_runtime import BotInstance
from app.runtime.platforms import RuntimePlatformBinding
from app.runtime.security import issue_runtime_token
from app.schemas.bot_runtime import RuntimeEventEnvelope
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from test_metering_postgres import postgres_session_factory as postgres_db  # noqa: F401


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    engine = create_engine(
        "sqlite+pysqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    testing_session = sessionmaker(
        bind=engine,
        autoflush=False,
        autocommit=False,
        expire_on_commit=False,
    )

    def override_get_db():
        with testing_session() as session:
            yield session

    app.state.runtime_test_sessions = testing_session
    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as test_client:
        yield test_client
    app.dependency_overrides.clear()
    Base.metadata.drop_all(engine)
    engine.dispose()


def register(client: TestClient, email: str) -> dict:
    response = client.post(
        "/auth/register",
        json={
            "email": email,
            "password": "correct-horse-battery",
            "display_name": "Runtime Test",
        },
    )
    assert response.status_code == 201, response.text
    from membership_fixture import grant_test_membership

    db_source = app.dependency_overrides[get_db]()
    try:
        grant_test_membership(next(db_source), response.json()["tenant"]["id"])
    finally:
        db_source.close()
    return response.json()


def headers(auth: dict, idempotency_key: str | None = None) -> dict[str, str]:
    result = {"Authorization": f"Bearer {auth['access_token']}"}
    if idempotency_key:
        result["Idempotency-Key"] = idempotency_key
    return result


def create_persona(client: TestClient, auth: dict) -> dict:
    provider = client.post(
        "/model-providers",
        headers=headers(auth),
        json={
            "name": "Runtime Test Provider",
            "provider_type": "deepseek",
            "base_url": "https://api.deepseek.com",
            "api_key": "sk-runtime-test-provider",
        },
    )
    assert provider.status_code == 201, provider.text

    persona = client.post(
        "/personas",
        headers=headers(auth),
        json={
            "name": "Runtime Persona",
            "slug": "runtime-persona",
            "description": "Runtime integration test",
            "system_prompt": "You are a concise assistant.",
            "model_source": "byok",
            "provider_id": provider.json()["id"],
            "model_name": "deepseek-chat",
            "temperature": 0.4,
            "top_p": 0.9,
            "max_tokens": 1024,
            "enabled": True,
        },
    )
    assert persona.status_code == 201, persona.text
    return persona.json()


def create_bot(client: TestClient, auth: dict, persona_id: str) -> dict:
    response = client.post(
        "/bot-instances",
        headers=headers(auth),
        json={"name": "Support Bot", "persona_id": persona_id},
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_bot_instances_are_tenant_scoped(client: TestClient) -> None:
    first = register(client, "runtime-owner-one@example.com")
    persona = create_persona(client, first)
    bot = create_bot(client, first, persona["id"])

    second = register(client, "runtime-owner-two@example.com")
    hidden = client.get(f"/bot-instances/{bot['id']}", headers=headers(second))
    assert hidden.status_code == 404

    cross_tenant_create = client.post(
        "/bot-instances",
        headers=headers(second),
        json={"name": "Foreign Persona Bot", "persona_id": persona["id"]},
    )
    assert cross_tenant_create.status_code == 404


def test_start_command_is_idempotent_and_deduplicated(client: TestClient) -> None:
    auth = register(client, "runtime-idempotency@example.com")
    persona = create_persona(client, auth)
    bot = create_bot(client, auth, persona["id"])

    first = client.post(
        f"/bot-instances/{bot['id']}/start",
        headers=headers(auth, "start-bot-once"),
    )
    second = client.post(
        f"/bot-instances/{bot['id']}/start",
        headers=headers(auth, "start-bot-once"),
    )
    third = client.post(
        f"/bot-instances/{bot['id']}/start",
        headers=headers(auth, "start-bot-retry"),
    )

    assert first.status_code == 202, first.text
    assert second.status_code == 202, second.text
    assert third.status_code == 202, third.text
    assert first.json()["command"]["id"] == second.json()["command"]["id"]
    assert first.json()["command"]["id"] != third.json()["command"]["id"]
    retry = client.post(
        f"/bot-instances/{bot['id']}/start", headers=headers(auth, "start-bot-retry")
    )
    assert retry.json()["command"]["id"] == third.json()["command"]["id"]
    unkeyed = client.post(f"/bot-instances/{bot['id']}/start", headers=headers(auth))
    assert unkeyed.json()["command"]["id"] in {
        first.json()["command"]["id"],
        third.json()["command"]["id"],
    }
    assert first.json()["desired_state"] == "running"


def test_persona_cannot_be_changed_while_runtime_is_running(client: TestClient) -> None:
    auth = register(client, "runtime-patch@example.com")
    persona = create_persona(client, auth)
    bot = create_bot(client, auth, persona["id"])

    # A queued start changes desired_state immediately; config edits are rejected
    # until Worker Manager has reconciled the instance to stopped.
    client.post(f"/bot-instances/{bot['id']}/start", headers=headers(auth))
    response = client.patch(
        f"/bot-instances/{bot['id']}",
        headers=headers(auth),
        json={"name": "Renamed Bot"},
    )
    assert response.status_code == 409


def test_runtime_event_schema_rejects_chat_content() -> None:
    with pytest.raises(ValidationError):
        RuntimeEventEnvelope(
            event_id=uuid4(),
            event_type="runtime.log",
            tenant_id=uuid4(),
            bot_instance_id=uuid4(),
            platform="system",
            correlation_id=uuid4(),
            occurred_at="2026-11-22T04:00:00Z",
            payload={"content": "this is a chat message and must not be persisted"},
        )


def test_command_replay_preserves_newer_intent(client: TestClient) -> None:
    owner = register(client, "intent@example.com")
    persona = create_persona(client, owner)
    bot = create_bot(client, owner, persona["id"])
    route = f"/bot-instances/{bot['id']}"
    noop = client.post(route + "/stop", headers=headers(owner, "initial-stop"))
    assert noop.json()["already_satisfied"]
    first = client.post(route + "/start", headers=headers(owner, "first"))
    assert (
        client.post(route + "/stop", headers=headers(owner, "initial-stop")).json()["desired_state"]
        == "running"
    )
    client.post(route + "/stop", headers=headers(owner, "next"))
    replay = client.post(route + "/start", headers=headers(owner, "first"))
    assert replay.json()["command"]["id"] == first.json()["command"]["id"]
    assert replay.json()["desired_state"] == "stopped"
    conflict = client.post(route + "/restart", headers=headers(owner, "first"))
    assert conflict.status_code == 409
    newest = client.post(route + "/start", headers=headers(owner, "new-intent"))
    assert newest.json()["command"]["id"] != first.json()["command"]["id"]


def test_runtime_events_validate_ownership_binding_and_deduplicate(
    client: TestClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "runtime_jwt_secret", "runtime-events-test-" * 3)
    owner = register(client, "runtime-events@example.com")
    persona = create_persona(client, owner)
    bot = create_bot(client, owner, persona["id"])
    with app.state.runtime_test_sessions() as db:
        entity = db.get(BotInstance, UUID(bot["id"]))
        entity.desired_state = entity.actual_state = "running"
        token = issue_runtime_token(db, entity, "runtime.events")
        db.commit()
    url = "/internal/runtime/v1/events"
    auth = {"Authorization": f"Bearer {token}"}
    event = {
        "event_id": str(uuid4()),
        "event_type": "runtime.log",
        "tenant_id": bot["tenant_id"],
        "bot_instance_id": bot["id"],
        "platform": "system",
        "correlation_id": str(uuid4()),
        "occurred_at": "2026-11-22T04:00:00Z",
        "payload": {"component": "bridge"},
    }
    assert (
        client.post(url, headers=auth, json={**event, "tenant_id": str(uuid4())}).status_code == 403
    )
    assert (
        client.post(url, headers=auth, json={**event, "bot_instance_id": str(uuid4())}).status_code
        == 403
    )
    assert client.post(url, headers=auth, json=event).json() == {
        "accepted": True,
        "duplicate": False,
    }
    assert client.post(url, headers=auth, json=event).json()["duplicate"]
    rejected = {**event, "event_id": str(uuid4()), "payload": {"error_code": "chat text here"}}
    assert client.post(url, headers=auth, json=rejected).status_code == 422
    logs_url = f"/bot-instances/{bot['id']}/logs"
    log_items = client.get(logs_url, headers=headers(owner)).json()["items"]
    assert [item["payload"] for item in log_items] == [{"component": "bridge"}]
    other = register(client, "foreign-log-reader@example.com")
    assert client.get(logs_url, headers=headers(other)).status_code == 404
    assert (
        client.get(f"/bot-instances/{bot['id']}/status", headers=headers(other)).status_code == 404
    )
    assert client.post(url, headers=auth, json={**event, "payload": {}}).status_code == 409
    # The server is the only source of a channel and its logged-in source account.
    binding = RuntimePlatformBinding(
        platform="wechat",
        channel_account_id=uuid4(),
        source_account_id=uuid4(),
        credential_ref="ref",
        config_version=1,
    )
    channel_event = {
        **event,
        "event_id": str(uuid4()),
        "platform": binding.platform,
        "channel_account_id": str(binding.channel_account_id),
        "source_account_id": str(binding.source_account_id),
    }
    assert client.post(url, headers=auth, json=channel_event).status_code == 403
    monkeypatch.setattr(runtime_internal, "runtime_platforms", lambda db, bot: (binding,))
    wrong_account = {**channel_event, "source_account_id": str(uuid4())}
    assert client.post(url, headers=auth, json=wrong_account).status_code == 403
    assert client.post(url, headers=auth, json=channel_event).status_code == 200
    assert (
        client.post(
            "/internal/runtime/v1/chat/completions",
            headers=auth,
            json={
                "messages": [{"role": "user", "content": "hello"}],
            },
        ).status_code
        == 401
    )
    assert client.delete(f"/bot-instances/{bot['id']}", headers=headers(owner)).status_code == 202
    assert client.post(url, headers=auth, json=event).status_code == 401


def test_postgres_lifecycle_key_serialized_across_sibling_bots(request, monkeypatch):
    sessions = request.getfixturevalue("postgres_db")

    def override_get_db():
        with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, get_db, override_get_db)
    with TestClient(app) as http:
        owner = register(http, "concurrent-lifecycle@example.com")
        persona = create_persona(http, owner)
        bots = [create_bot(http, owner, persona["id"]) for _ in range(2)]
        barrier = Barrier(2)

        def start(bot):
            barrier.wait(timeout=10)
            return http.post(
                f"/bot-instances/{bot['id']}/start", headers=headers(owner, "tenant-wide-key")
            )

        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(start, bots))
        assert sorted(r.status_code for r in responses) == [202, 409]
        rejected = next(r for r in responses if r.status_code == 409)
        assert rejected.json()["detail"]["code"] == "runtime_idempotency_conflict"
        states = http.get("/bot-instances", headers=headers(owner)).json()
        assert sorted(bot["desired_state"] for bot in states) == ["running", "stopped"]
