# AstrBot runtime

The image builds AstrBot v4.29.4 from commit `61335414433db721b3f7ecc93f90deafe0a59d78`. Each instance has its own internal Docker network shared with the control-plane API.

The signed console endpoint on port 6188 becomes available after the headless AstrBot core initializes its configured provider. A console message calls AstrBot's `Context.llm_generate`. Its OpenAI provider posts to the loopback bridge on port 18789, which loads the current scoped JWT and forwards to `/internal/runtime/v1/chat/completions`. The server binds the Persona and resolves its provider and published knowledge. The response includes the reply, the request UUID and citations. The same UUID identifies retries within the gateway.

The manager mounts instance config and data read-only. With zero retention, AstrBot writes its SQLite database and temporary files to a size-limited tmpfs at `/tmp`; container stop and restart discard these files. CPU, memory, PID count, Docker log rotation and dropped capabilities are configured per instance. The instance receives neither Docker nor model-provider credentials. The bridge reports a heartbeat only after the AstrBot provider is ready. Phase 8 platform bindings use the shared contract in `docs/contracts/bot-runtime-v1.md`.

To build the image locally:

```bash
docker build -f apps/astrbot-runtime/Dockerfile -t supernova-astrbot-runtime:4.29.4-6133541 .
```

The runtime-image workflow boots a container with a read-only root filesystem and runs `tests/provider_smoke.py` against the actual AstrBot provider and a loopback test gateway.
