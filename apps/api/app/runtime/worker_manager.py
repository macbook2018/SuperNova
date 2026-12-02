from __future__ import annotations

import argparse
import os
import shutil
import socket
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID, uuid4

import structlog
from docker.errors import NotFound
from sqlalchemy import func, or_, select

from app.core.config import get_settings
from app.db.session import SessionLocal
from app.models.bot_runtime import (
    BotInstance,
    BotRuntimeCommand,
    BotRuntimeCredential,
    BotRuntimeEvent,
)
from app.models.catalog import Persona
from app.runtime.ingress import ingress_key
from app.runtime.platforms import runtime_platforms
from app.runtime.provider import DockerRuntimeProvider

logger = structlog.get_logger()
WORKER_ID = f"runtime-{socket.gethostname()}-{uuid4().hex[:8]}"


def _provider() -> DockerRuntimeProvider:
    settings = get_settings()
    return DockerRuntimeProvider(
        image=settings.astrbot_runtime_image,
        runtime_root=settings.runtime_data_root,
        memory_limit=settings.runtime_memory_limit,
        cpu_limit=settings.runtime_cpu_limit,
        pids_limit=settings.runtime_pids_limit,
        compose_project=settings.runtime_gateway_compose_project,
        disk_limit_bytes=settings.runtime_disk_limit_bytes,
    )


def claim_command() -> UUID | None:
    settings = get_settings()
    now = datetime.now(UTC)
    with SessionLocal() as db:
        command = db.scalar(
            select(BotRuntimeCommand)
            .where(
                or_(
                    (BotRuntimeCommand.status == "queued")
                    & (BotRuntimeCommand.available_at <= now),
                    (BotRuntimeCommand.status == "leased")
                    & (BotRuntimeCommand.lease_expires_at < now),
                )
            )
            .order_by(BotRuntimeCommand.available_at, BotRuntimeCommand.created_at)
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        if command is None:
            return None
        if command.attempts >= command.max_attempts:
            command.status = "failed"
            command.error_code = "runtime_max_attempts_exceeded"
            command.worker_id = None
            command.lease_expires_at = None
            command.completed_at = now
            bot = db.get(BotInstance, command.bot_instance_id)
            if bot is not None:
                bot.actual_state = "failed"
                bot.last_error_code = command.error_code
                _write_event(db, bot, "runtime.error", {"error_code": command.error_code})
            db.commit()
            return None
        command.status = "leased"
        command.attempts += 1
        command.worker_id = WORKER_ID
        command.lease_expires_at = now + timedelta(seconds=settings.runtime_worker_lease_seconds)
        db.commit()
        return command.id


def _issue_runtime_config(db, bot: BotInstance, persona: Persona) -> dict:
    from app.runtime.security import issue_runtime_token

    settings = get_settings()
    _revoke_credentials(db, bot)
    # Persist replacements before atomically publishing their file. The outer
    # transaction holds a NO KEY UPDATE lock, compatible with the credential
    # FK check; old tokens remain valid until publication and outer commit.
    with SessionLocal() as issuer:
        credentials = {
            scope: issue_runtime_token(issuer, bot, scope)
            for scope in ("chat.completions", "runtime.heartbeat", "runtime.events")
        }
        issuer.commit()
    return {
        "config": {
            "schema_version": 1,
            "tenant_id": str(bot.tenant_id),
            "bot_instance_id": str(bot.id),
            "persona_id": str(persona.id),
            "runtime_version": bot.runtime_version,
            "config_version": bot.config_version,
            "gateway": {
                "base_url": settings.runtime_gateway_base_url.rstrip("/"),
                "model": persona.slug,
                "credential_ref": "/etc/supernova/runtime-credentials.json",
            },
            "platforms": [entry.model_dump(mode="json") for entry in runtime_platforms(db, bot)],
            "storage": {"data_dir": "/var/lib/astrbot", "session_retention_days": 0},
        },
        "credentials": {**credentials, "ingress_key": ingress_key(bot, settings)},
    }


def _write_event(db, bot: BotInstance, event_type: str, payload: dict) -> None:
    allowed = {
        "level",
        "component",
        "error_code",
        "retryable",
        "attempt",
        "duration_ms",
        "state",
        "resource_id",
        "code",
        "reason_code",
    }
    db.add(
        BotRuntimeEvent(
            id=uuid4(),
            tenant_id=bot.tenant_id,
            bot_instance_id=bot.id,
            event_type=event_type,
            schema_version=1,
            platform="system",
            correlation_id=uuid4(),
            occurred_at=datetime.now(UTC),
            payload_json={key: value for key, value in payload.items() if key in allowed},
        )
    )


def _revoke_credentials(db, bot: BotInstance) -> None:
    now = datetime.now(UTC)
    credentials = db.scalars(
        select(BotRuntimeCredential).where(
            BotRuntimeCredential.tenant_id == bot.tenant_id,
            BotRuntimeCredential.bot_instance_id == bot.id,
            BotRuntimeCredential.revoked_at.is_(None),
        )
    ).all()
    for credential in credentials:
        credential.revoked_at = now


def _process(command_id: UUID, provider: DockerRuntimeProvider) -> None:
    with SessionLocal() as db:
        command = db.scalar(
            select(BotRuntimeCommand)
            .where(
                BotRuntimeCommand.id == command_id,
                BotRuntimeCommand.worker_id == WORKER_ID,
                BotRuntimeCommand.status == "leased",
            )
            .with_for_update()
        )
        if command is None:
            return
        bot = db.scalar(
            select(BotInstance)
            .where(
                BotInstance.id == command.bot_instance_id,
                BotInstance.tenant_id == command.tenant_id,
            )
            .with_for_update(key_share=True)
        )
        if bot is None:
            command.status = "failed"
            command.error_code = "runtime_bot_not_found"
            command.completed_at = datetime.now(UTC)
            db.commit()
            return

        action = command.command
        try:
            # A newer console command may have changed the desired state while
            # this command was queued or its previous worker had lost its lease.
            target = {"start": "running", "restart": "running", "stop": "stopped"}
            if action in target and bot.desired_state != target[action]:
                command.status = "cancelled"
                command.completed_at = datetime.now(UTC)
                command.lease_expires_at = None
                command.worker_id = None
                db.commit()
                return
            already_started = False
            if action == "start" and bot.runtime_resource_id and bot.actual_state in {
                "starting", "running"
            }:
                try:
                    already_started = provider.inspect(bot.runtime_resource_id)["running"]
                except NotFound:
                    pass
            if already_started:
                pass  # A different idempotency key can refer to the same desired state.
            elif action == "update_config" and bot.desired_state != "running":
                _revoke_credentials(db, bot)
                _write_event(db, bot, "runtime.config_updated", {"state": bot.desired_state})
            elif action in {"start", "restart", "update_config"}:
                persona = db.scalar(
                    select(Persona).where(
                        Persona.id == bot.persona_id, Persona.tenant_id == bot.tenant_id
                    )
                )
                if persona is None or not persona.enabled:
                    raise RuntimeError("runtime_persona_unavailable")
                config = _issue_runtime_config(db, bot, persona)
                resource_id = provider.provision(
                    tenant_id=bot.tenant_id, bot_instance_id=bot.id, runtime_config=config
                )
                bot.runtime_resource_id = resource_id
                bot.actual_state = "starting"
                bot.last_heartbeat_at = None
                bot.last_error_code = None
                if (
                    action in {"restart", "update_config"}
                    and provider.inspect(resource_id)["running"]
                ):
                    provider.restart(resource_id)
                else:
                    provider.start(resource_id)
                _write_event(
                    db,
                    bot,
                    "runtime.state_changed",
                    {"state": "starting", "resource_id": resource_id, "component": "worker"},
                )
            elif action == "stop":
                provider.stop(
                    bot.runtime_resource_id or DockerRuntimeProvider.resource_name(bot.id)
                )
                _revoke_credentials(db, bot)
                bot.actual_state = "stopped"
                _write_event(db, bot, "runtime.state_changed", {"state": "stopped"})
            elif action == "delete":
                resource_id = bot.runtime_resource_id or DockerRuntimeProvider.resource_name(bot.id)
                provider.delete(resource_id, delete_volumes=True)
                instance_root = (
                    Path(get_settings().runtime_data_root) / bot.tenant_id.hex / bot.id.hex
                )
                if instance_root.exists():
                    shutil.rmtree(instance_root)
                _revoke_credentials(db, bot)
                command.status = "succeeded"
                command.completed_at = datetime.now(UTC)
                db.flush()
                db.delete(bot)
                db.commit()
                return
            else:
                raise RuntimeError("runtime_command_unsupported")

            command.status = "succeeded"
            command.completed_at = datetime.now(UTC)
            command.lease_expires_at = None
            command.worker_id = None
            db.commit()
        except Exception as exc:
            db.rollback()
            current = db.scalar(
                select(BotRuntimeCommand).where(
                    BotRuntimeCommand.id == command_id, BotRuntimeCommand.worker_id == WORKER_ID
                )
            )
            if current is None:
                return
            now = datetime.now(UTC)
            code = str(exc)
            current.error_code = (
                code
                if code.startswith("runtime_")
                and code.replace("_", "").isalnum()
                and len(code) <= 100
                else f"runtime_{exc.__class__.__name__}"
            )
            current.worker_id = None
            current.lease_expires_at = None
            if current.attempts >= current.max_attempts:
                current.status = "failed"
                current.completed_at = now
                failed_bot = db.scalar(
                    select(BotInstance).where(
                        BotInstance.id == current.bot_instance_id,
                        BotInstance.tenant_id == current.tenant_id,
                    )
                )
                if failed_bot is not None:
                    failed_bot.actual_state = "failed"
                    failed_bot.last_error_code = current.error_code
                    _write_event(
                        db,
                        failed_bot,
                        "runtime.error",
                        {
                            "level": "error",
                            "component": "worker",
                            "error_code": current.error_code,
                        },
                    )
            else:
                current.status = "queued"
                current.available_at = now + timedelta(
                    seconds=min(300, 2 ** min(current.attempts, 8))
                )
            db.commit()
            logger.warning(
                "runtime_command_failed",
                command_id=str(command_id),
                attempts=current.attempts,
                error_code=current.error_code,
            )


def _refresh_due_credentials(provider: DockerRuntimeProvider, *, force: bool = False) -> None:
    now = datetime.now(UTC)
    refresh_before = now + timedelta(seconds=180)
    with SessionLocal() as db:
        bot_ids = db.scalars(
            select(BotInstance.id).where(
                BotInstance.desired_state == "running",
                BotInstance.runtime_resource_id.is_not(None),
            )
        ).all()
    for bot_id in bot_ids:
        with SessionLocal() as db:
            bot = db.scalar(
                select(BotInstance)
                .where(
                    BotInstance.id == bot_id,
                    BotInstance.desired_state == "running",
                    BotInstance.actual_state.in_(("running", "starting", "unhealthy")),
                )
                .with_for_update(skip_locked=True, key_share=True)
            )
            if bot is None or (
                bot.actual_state == "unhealthy"
                and bot.last_error_code != "runtime_heartbeat_timeout"
            ):
                continue
            expires_at = db.scalar(
                select(func.min(BotRuntimeCredential.expires_at)).where(
                    BotRuntimeCredential.tenant_id == bot.tenant_id,
                    BotRuntimeCredential.bot_instance_id == bot.id,
                    BotRuntimeCredential.revoked_at.is_(None),
                )
            )
            if expires_at is not None:
                if expires_at.tzinfo is None:
                    expires_at = expires_at.replace(tzinfo=UTC)
                if expires_at > refresh_before and not force and bot.actual_state != "unhealthy":
                    continue
            persona = db.scalar(
                select(Persona).where(
                    Persona.id == bot.persona_id,
                    Persona.tenant_id == bot.tenant_id,
                    Persona.enabled.is_(True),
                )
            )
            if persona is None:
                continue
            try:
                config = _issue_runtime_config(db, bot, persona)
                resource_id = provider.provision(
                    tenant_id=bot.tenant_id,
                    bot_instance_id=bot.id,
                    runtime_config=config,
                )
                if bot.actual_state == "unhealthy":
                    provider.restart(resource_id)
                    bot.actual_state = "starting"
                    bot.last_heartbeat_at = None
                    bot.last_error_code = "runtime_recovery_started"
                else:
                    provider.start(resource_id)
                db.commit()
            except Exception as exc:
                db.rollback()
                logger.warning(
                    "runtime_credential_refresh_failed",
                    bot_instance_id=str(bot.id),
                    error_type=exc.__class__.__name__,
                )


def _directory_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return total
    for root, directories, filenames in os.walk(path, followlinks=False):
        directories[:] = [name for name in directories if not (Path(root) / name).is_symlink()]
        for filename in filenames:
            target = Path(root) / filename
            try:
                total += target.lstat().st_size
            except OSError:
                continue
    return total


def _enforce_disk_quotas(provider: DockerRuntimeProvider) -> None:
    settings = get_settings()
    with SessionLocal() as db:
        bots = db.scalars(
            select(BotInstance).where(
                BotInstance.desired_state == "running",
                BotInstance.actual_state.in_(("starting", "running", "unhealthy")),
                BotInstance.runtime_resource_id.is_not(None),
            )
        ).all()
        for bot in bots:
            data_dir = Path(settings.runtime_data_root) / bot.tenant_id.hex / bot.id.hex / "data"
            if bot.last_error_code == "runtime_disk_quota_exceeded":
                continue
            used_bytes = _directory_size(data_dir)
            if used_bytes <= settings.runtime_disk_limit_bytes:
                continue
            try:
                provider.stop(bot.runtime_resource_id)
                error_code = "runtime_disk_quota_exceeded"
            except Exception:
                error_code = "runtime_disk_quota_stop_failed"
            _revoke_credentials(db, bot)
            bot.actual_state = "unhealthy"
            bot.last_error_code = error_code
            _write_event(
                db,
                bot,
                "runtime.error",
                {
                    "level": "error",
                    "component": "disk-quota-monitor",
                    "error_code": error_code,
                },
            )
        db.commit()


def _mark_heartbeat_timeouts(provider: DockerRuntimeProvider) -> None:
    settings = get_settings()
    cutoff = datetime.now(UTC) - timedelta(seconds=settings.runtime_heartbeat_timeout_seconds)
    with SessionLocal() as db:
        bots = db.scalars(
            select(BotInstance).where(
                BotInstance.desired_state == "running",
                BotInstance.actual_state.in_(("starting", "running")),
            )
        ).all()
        for bot in bots:
            reference_time = bot.last_heartbeat_at or bot.updated_at
            if reference_time.tzinfo is None:
                reference_time = reference_time.replace(tzinfo=UTC)
            if reference_time > cutoff:
                continue
            if bot.last_error_code == "runtime_recovery_started":
                # A recovered process had a full heartbeat window. Leave
                # further restarts to an explicit console command.
                try:
                    provider.stop(bot.runtime_resource_id)
                    bot.last_error_code = "runtime_heartbeat_recovery_exhausted"
                except Exception:
                    bot.last_error_code = "runtime_heartbeat_stop_failed"
                _revoke_credentials(db, bot)
                bot.actual_state = "failed"
            else:
                bot.actual_state = "unhealthy"
                bot.last_error_code = "runtime_heartbeat_timeout"
            _write_event(
                db,
                bot,
                "runtime.error",
                {
                    "level": "error",
                    "component": "heartbeat-monitor",
                    "error_code": bot.last_error_code,
                },
            )
        db.commit()


def run_forever() -> None:
    settings = get_settings()
    provider = _provider()
    logger.info("runtime_worker_manager_started", worker_id=WORKER_ID)
    next_maintenance = 0.0
    while True:
        now = time.monotonic()
        if now >= next_maintenance:
            _refresh_due_credentials(provider, force=not next_maintenance)
            _mark_heartbeat_timeouts(provider)
            _enforce_disk_quotas(provider)
            next_maintenance = now + 30.0
        command_id = claim_command()
        if command_id is None:
            time.sleep(settings.runtime_worker_poll_seconds)
            continue
        _process(command_id, provider)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    if args.check:
        with SessionLocal() as db:
            db.execute(select(1))
        _provider().client.ping()
        print("runtime worker manager database and Docker checks passed")
        return
    run_forever()


if __name__ == "__main__":
    main()
