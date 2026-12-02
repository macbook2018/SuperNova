from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Protocol
from uuid import UUID

import docker
from docker.errors import NotFound


class RuntimeProvider(Protocol):
    def provision(self, *, tenant_id: UUID, bot_instance_id: UUID, runtime_config: dict) -> str: ...
    def start(self, resource_id: str) -> None: ...
    def stop(self, resource_id: str) -> None: ...
    def restart(self, resource_id: str) -> None: ...
    def delete(self, resource_id: str, *, delete_volumes: bool = True) -> None: ...
    def inspect(self, resource_id: str) -> dict: ...
    def logs(
        self, resource_id: str, *, cursor: str | None = None, limit: int = 100
    ) -> list[str]: ...


class DockerRuntimeProvider:
    """Docker provider. Only the dedicated Worker Manager may instantiate this class."""

    def __init__(
        self,
        *,
        image: str,
        runtime_root: str,
        memory_limit: str = "512m",
        cpu_limit: float = 1.0,
        pids_limit: int = 128,
        compose_project: str = "supernova",
        disk_limit_bytes: int = 2 * 1024**3,
    ) -> None:
        if not image or image.endswith(":latest") or image == "latest":
            raise ValueError("AstrBot runtime image must use an immutable pinned tag")
        if not re.fullmatch(r"[a-zA-Z0-9_.:/-]+(?:@sha256:[0-9a-f]{64})?", image) or (
            "@" not in image and ":" not in image.rsplit("/", 1)[-1]
        ):
            raise ValueError("Invalid runtime image reference")
        self.client = docker.from_env(timeout=30)
        self.image = image
        self.runtime_root = Path(runtime_root).resolve()
        self.disk_limit_bytes = disk_limit_bytes
        self.memory_limit = memory_limit
        self.cpu_limit = cpu_limit
        self.pids_limit = pids_limit
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", compose_project):
            raise ValueError("runtime_compose_project_invalid")
        self.compose_project = compose_project

    @staticmethod
    def resource_name(bot_instance_id: UUID) -> str:
        return f"supernova-astrbot-{bot_instance_id.hex}"

    @staticmethod
    def _network_name(bot_instance_id: UUID) -> str:
        return f"snv-runtime-{bot_instance_id.hex[:20]}"

    def provision(self, *, tenant_id: UUID, bot_instance_id: UUID, runtime_config: dict) -> str:
        name = self.resource_name(bot_instance_id)
        instance_root = self.runtime_root / tenant_id.hex / bot_instance_id.hex
        instance_root.mkdir(parents=True, exist_ok=True, mode=0o700)
        instance_root.chmod(0o700)
        config_dir = instance_root / "config"
        config_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        data_dir = instance_root / "data"
        data_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Dedicated non-root AstrBot UID must be able to read its private config.
        os.chown(config_dir, 10001, 10001)
        os.chown(data_dir, 10001, 10001)
        config_payload = runtime_config.get("config", runtime_config)
        credentials_payload = runtime_config.get("credentials", {})
        for filename, payload in (
            ("runtime.json", config_payload),
            ("runtime-credentials.json", credentials_payload),
        ):
            target = config_dir / filename
            temporary = config_dir / f".{filename}.tmp"
            temporary.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            temporary.chmod(0o600)
            os.chown(temporary, 10001, 10001)
            temporary.replace(target)
            target.chmod(0o600)

        labels = {
            "com.supernova.managed": "true",
            "com.supernova.tenant_id": str(tenant_id),
            "com.supernova.bot_instance_id": str(bot_instance_id),
        }
        network_name = self._network_name(bot_instance_id)
        try:
            network = self.client.networks.get(network_name)
            if any(network.attrs.get("Labels", {}).get(k) != v for k, v in labels.items()):
                raise RuntimeError("runtime_network_label_mismatch")
        except NotFound:
            network = self.client.networks.create(
                network_name, driver="bridge", internal=True, labels=labels, check_duplicate=True
            )

        api_candidates = self.client.containers.list(
            filters={
                "label": [
                    "com.docker.compose.service=api",
                    f"com.docker.compose.project={self.compose_project}",
                ]
            }
        )
        if len(api_candidates) != 1:
            raise RuntimeError("runtime_gateway_container_not_unique")
        api_container = api_candidates[0]
        network.reload()
        connected_ids = set((network.attrs.get("Containers") or {}).keys())
        if api_container.id not in connected_ids:
            network.connect(api_container, aliases=["api"])

        try:
            container = self.client.containers.get(name)
            if any(container.labels.get(key) != value for key, value in labels.items()):
                raise RuntimeError("runtime_resource_label_mismatch")
            if container.attrs.get("Config", {}).get("Image") == self.image:
                return name
            # The server has deployed another immutable build of the same
            # pinned AstrBot version. Recreate only this managed container.
            container.remove(force=True, v=True)
        except NotFound:
            pass

        self.client.containers.create(
            image=self.image,
            name=name,
            detach=True,
            init=True,
            labels=labels,
            network=network.name,
            environment={"SUPERNOVA_RUNTIME_CONFIG": "/etc/supernova/runtime.json"},
            volumes={
                str(config_dir): {"bind": "/etc/supernova", "mode": "ro"},
                str(instance_root / "data"): {"bind": "/var/lib/astrbot", "mode": "ro"},
            },
            user="10001:10001",
            mem_limit=self.memory_limit,
            memswap_limit=self.memory_limit,
            nano_cpus=int(self.cpu_limit * 1_000_000_000),
            pids_limit=self.pids_limit,
            read_only=True,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges:true"],
            # Session retention is zero. All runtime writes use a size-limited tmpfs;
            # a writable host bind would allow writes faster than the periodic monitor.
            tmpfs={
                "/tmp": f"rw,noexec,nosuid,nodev,size={min(self.disk_limit_bytes, 128 * 1024**2)}"
            },
            log_config=docker.types.LogConfig(
                type="json-file", config={"max-size": "1m", "max-file": "2"}
            ),
            restart_policy={"Name": "unless-stopped"},
        )
        return name

    def _container(self, resource_id: str):
        if not re.fullmatch(r"supernova-astrbot-[0-9a-f]{32}", resource_id):
            raise ValueError("runtime_resource_id_invalid")
        container = self.client.containers.get(resource_id)
        bot_id = UUID(hex=resource_id.removeprefix("supernova-astrbot-"))
        if container.labels.get("com.supernova.managed") != "true" or container.labels.get(
            "com.supernova.bot_instance_id"
        ) != str(bot_id):
            raise RuntimeError("runtime_resource_label_mismatch")
        return container

    def start(self, resource_id: str) -> None:
        container = self._container(resource_id)
        if container.status != "running":
            container.start()

    def stop(self, resource_id: str) -> None:
        try:
            container = self._container(resource_id)
        except NotFound:
            return
        if container.status == "running":
            container.stop(timeout=20)

    def restart(self, resource_id: str) -> None:
        self._container(resource_id).restart(timeout=20)

    def delete(self, resource_id: str, *, delete_volumes: bool = True) -> None:
        if not re.fullmatch(r"supernova-astrbot-[0-9a-f]{32}", resource_id):
            raise ValueError("runtime_resource_id_invalid")
        bot_id = UUID(hex=resource_id.removeprefix("supernova-astrbot-"))
        try:
            container = self._container(resource_id)
            tenant_id = UUID(container.labels["com.supernova.tenant_id"])
            container.remove(force=True, v=True)
            instance_root = self.runtime_root / tenant_id.hex / bot_id.hex
            if delete_volumes and instance_root.exists():
                shutil.rmtree(instance_root)
        except NotFound:
            pass
        try:
            network = self.client.networks.get(self._network_name(bot_id))
            if network.attrs.get("Labels", {}).get("com.supernova.bot_instance_id") != str(bot_id):
                raise RuntimeError("runtime_network_label_mismatch")
            # Docker refuses to remove networks while the API is attached.
            network.reload()
            for container_id in network.attrs.get("Containers") or {}:
                network.disconnect(container_id, force=True)
            network.remove()
        except NotFound:
            pass

    def inspect(self, resource_id: str) -> dict:
        container = self._container(resource_id)
        container.reload()
        state = container.attrs.get("State", {})
        return {
            "resource_id": resource_id,
            "status": container.status,
            "running": bool(state.get("Running")),
            "exit_code": state.get("ExitCode"),
            "oom_killed": bool(state.get("OOMKilled")),
            "error": (state.get("Error") or "")[:256],
        }

    def logs(self, resource_id: str, *, cursor: str | None = None, limit: int = 100) -> list[str]:
        if not 1 <= limit <= 500:
            raise ValueError("runtime_log_limit_invalid")
        output = self._container(resource_id).logs(
            stdout=True,
            stderr=True,
            tail=limit,
            since=int(cursor) if cursor and cursor.isdigit() else None,
            timestamps=True,
        )
        return output.decode("utf-8", errors="replace").splitlines()
