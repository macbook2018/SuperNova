from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from app.models.bot_runtime import BotInstance, BotRuntimeCommand, BotRuntimeCredential
from app.models.catalog import Persona
from app.models.identity import Tenant, TenantMembership, User
from app.runtime import worker_manager as manager
from app.runtime.provider import DockerRuntimeProvider
from app.runtime.security import authenticate_runtime_token
from fastapi import HTTPException
from sqlalchemy import select
from test_metering_postgres import postgres_session_factory as postgres_db  # noqa: F401


def test_manager_restart_rotates_before_publishing_and_recovers_lease(
    request,
    monkeypatch,
    tmp_path,
):
    sessions = request.getfixturevalue("postgres_db")
    monkeypatch.setattr(manager, "SessionLocal", sessions)
    monkeypatch.setattr(manager.get_settings(), "runtime_jwt_secret", "test-runtime:" + "x" * 32)
    monkeypatch.setattr(manager.get_settings(), "runtime_data_root", str(tmp_path))
    tenant_id, user_id, persona_id, bot_id = (uuid4() for _ in range(4))
    with sessions.begin() as db:
        db.add(Tenant(id=tenant_id, name="Recovery"))
        db.add(User(id=user_id, email="runtime@example.test", password_hash="x", display_name="R"))
        db.flush()
        db.add(TenantMembership(tenant_id=tenant_id, user_id=user_id))
        db.add(
            Persona(
                id=persona_id,
                tenant_id=tenant_id,
                name="Recovery",
                slug="recovery",
                model_name="fixture",
                system_prompt="fixture",
            )
        )
        db.flush()
        db.add(
            BotInstance(
                id=bot_id,
                tenant_id=tenant_id,
                persona_id=persona_id,
                created_by_user_id=user_id,
                name="Recovery",
                desired_state="running",
            )
        )
        db.flush()
        command = BotRuntimeCommand(
            tenant_id=tenant_id,
            bot_instance_id=bot_id,
            command="start",
            idempotency_key="start",
            status="leased",
            worker_id="crashed-worker",
            attempts=1,
            lease_expires_at=datetime.now(UTC) - timedelta(minutes=4),
        )
        db.add(command)
    issued = []
    state = {"started": 0, "removed": 0}
    resource_name = DockerRuntimeProvider.resource_name(bot_id)

    class Provider:
        def provision(self, **params):
            tokens = params["runtime_config"]["credentials"]
            assert len(tokens["ingress_key"]) == 64
            with sessions() as observer:
                # Both generations validate during the atomic credential-file switch.
                authenticate_runtime_token(
                    observer, tokens["runtime.heartbeat"], "runtime.heartbeat"
                )
                if issued:
                    authenticate_runtime_token(observer, issued[-1], "runtime.heartbeat")
            issued.append(tokens["runtime.heartbeat"])
            return resource_name

        def start(self, resource_id):
            assert resource_id == resource_name
            state["started"] += 1

        def restart(self, resource_id):
            self.start(resource_id)

        def inspect(self, resource_id):
            return {"running": True}

        def delete(self, resource_id, *, delete_volumes):
            assert resource_id == resource_name and delete_volumes
            state["removed"] += 1

    provider = Provider()
    assert manager.claim_command() == command.id
    manager._process(command.id, provider)
    with sessions.begin() as db:
        assert db.get(BotRuntimeCommand, command.id).status == "succeeded"
        bot = db.get(BotInstance, bot_id)
        assert bot.actual_state == "starting"
        bot.actual_state = "unhealthy"
        bot.last_error_code = "runtime_heartbeat_timeout"
    # Simulate long manager outage, then immediate reconciliation on startup.
    manager._refresh_due_credentials(provider, force=True)
    with sessions() as db:
        assert len(issued) == 2 and state["started"] == 2
        with pytest.raises(HTTPException) as denied:
            authenticate_runtime_token(db, issued[0], "runtime.heartbeat")
        assert denied.value.status_code == 401
        authenticate_runtime_token(db, issued[1], "runtime.heartbeat")
        bot = db.get(BotInstance, bot_id)
        bot.actual_state = "running"
        db.add(
            BotRuntimeCommand(
                tenant_id=tenant_id,
                bot_instance_id=bot_id,
                command="start",
                idempotency_key="start-again",
            )
        )
        db.commit()
    manager._process(manager.claim_command(), provider)
    assert len(issued) == 2
    with sessions.begin() as db:
        db.get(BotInstance, bot_id).desired_state = "deleting"
        db.add(
            BotRuntimeCommand(
                tenant_id=tenant_id,
                bot_instance_id=bot_id,
                command="delete",
                idempotency_key="delete",
            )
        )
    manager._process(manager.claim_command(), provider)
    with sessions() as db:
        assert state["removed"] == 1 and db.get(BotInstance, bot_id) is None
        assert db.scalar(select(BotRuntimeCredential)) is None
        with pytest.raises(HTTPException) as denied:
            authenticate_runtime_token(db, issued[1], "runtime.heartbeat")
        assert denied.value.status_code == 401
