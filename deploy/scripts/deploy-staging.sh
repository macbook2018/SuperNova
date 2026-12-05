#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

TAG="${1:-}"
if [[ ! "$TAG" =~ ^[0-9a-f]{40}$ || ( $# != 1 && $# != 4 ) ]]; then
  echo "Usage: ./deploy-staging.sh <40-character-git-commit-sha> [api-digest console-digest astrbot-digest]"
  exit 2
fi
if [[ ! -f .env ]]; then
  echo "Missing .env. Run ./bootstrap-staging.sh first."
  exit 1
fi

# Protect the shared Staging stack even when deployments are started outside GitHub Actions.
# The lock is held for the entire deployment, including image pulls and database migrations.
if ! command -v flock >/dev/null 2>&1; then
  echo "Required command 'flock' is unavailable; refusing an unlocked deployment."
  exit 1
fi
exec 9>"$APP_DIR/.deploy-staging.lock"
if ! flock -w 1200 9; then
  echo "Timed out waiting for the Staging deployment lock after 20 minutes."
  exit 75
fi
echo "Acquired Staging deployment lock."

umask 077
release="releases/$TAG.env"
# The existing SSH deployment entry accepts the SHA. Its accompanying upload
# is data. Validate it and any existing release before touching host settings.
python3 - "$@" <<'PY'
import os
import re
import stat
import sys
import tempfile
from pathlib import Path

sha, *arguments = sys.argv[1:]
manifest = Path(f"phase7-images-{sha}.txt")
release = Path("releases", f"{sha}.env")
digest = rb"(sha256:[0-9a-f]{64})"
repository = b"macbook201808/supernova@"
services = (b"API", b"CONSOLE", b"ASTRBOT_RUNTIME")
prefixes = [b"SUPERNOVA_" + service + b"_IMAGE=" + repository for service in services]
release_pattern = b"".join(re.escape(prefix) + digest + b"\n" for prefix in prefixes)
upload_pattern = (b"SHA=" + sha.encode() + b"\nAPI_DIGEST=" + digest
                  + b"\nCONSOLE_DIGEST=" + digest + b"\nASTRBOT_DIGEST=" + digest + b"\n")


def read_digests(path, pattern):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError:
        sys.exit(f"Cannot open regular file {path}")
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            sys.exit(f"Expected regular file {path}")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            data = stream.read(513)
    finally:
        os.close(fd)
    match = re.fullmatch(pattern, data)
    if not match:
        sys.exit(f"Invalid release data in {path}")
    return match.groups()


if release.parent.is_symlink():
    sys.exit("Invalid releases directory")
uploaded = read_digests(manifest, upload_pattern)
existing = read_digests(release, release_pattern)
supplied = tuple(value.encode() for value in arguments)
if any(not re.fullmatch(digest, value) for value in supplied):
    sys.exit("Invalid registry digest argument")
digests = supplied or uploaded or existing
if not digests:
    sys.exit(f"Missing CI image manifest {manifest}")
if any(candidate and candidate != digests for candidate in (uploaded, existing)):
    sys.exit(f"Conflicting image digests for commit {sha}")
if existing is None:
    release.parent.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=release.parent, prefix=".images.") as pending:
        for prefix, value in zip(prefixes, digests):
            pending.write(prefix + value + b"\n")
        pending.flush()
        os.link(pending.name, release)
PY

chmod 600 .env
# Existing Phase 6 hosts have no runtime signing key. Generate it only once,
# under the deployment lock, without evaluating or printing the server's .env.
if ! grep -Eq '^[[:space:]]*(export[[:space:]]+)?SUPERNOVA_RUNTIME_JWT_SECRET[[:space:]]*=' .env; then
  tmp_env="$(mktemp "$APP_DIR/.env.XXXXXXXX")"
  trap 'rm -f "$tmp_env"' EXIT
  cat .env > "$tmp_env"
  jwt_secret="$(openssl rand -hex 32)"
  printf '\nSUPERNOVA_RUNTIME_JWT_SECRET=%s\n' "$jwt_secret" >> "$tmp_env"
  unset jwt_secret
  mv "$tmp_env" .env
fi

export SUPERNOVA_IMAGE_TAG="$TAG"
# Compose gives inherited variables precedence over both --env-file inputs.
unset SUPERNOVA_API_IMAGE SUPERNOVA_CONSOLE_IMAGE SUPERNOVA_ASTRBOT_RUNTIME_IMAGE
mkdir -p backups
COMPOSE=(docker compose --project-name supernova-staging --env-file .env --env-file "$release" -f compose.staging.yaml)
"${COMPOSE[@]}" config --quiet

while IFS='=' read -r _ image_ref; do
  [[ "$image_ref" =~ ^macbook201808/supernova@sha256:[0-9a-f]{64}$ ]] || exit 2
  echo "Release $TAG image $image_ref"
  docker pull "$image_ref"
done < "$release"

"${COMPOSE[@]}" up -d postgres redis

wait_for_service_health() {
  local service="$1"
  local container_id=""
  local status=""
  container_id="$("${COMPOSE[@]}" ps -q "$service")"
  if [[ -z "$container_id" ]]; then
    echo "Container for $service was not created."
    return 1
  fi
  for attempt in $(seq 1 60); do
    status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$container_id" 2>/dev/null || true)"
    if [[ "$status" == "healthy" ]]; then
      return 0
    fi
    if [[ "$status" == "unhealthy" || "$status" == "exited" ]]; then
      docker logs --tail 80 "$container_id" || true
      echo "$service entered state: $status"
      return 1
    fi
    sleep 2
  done
  docker logs --tail 80 "$container_id" || true
  echo "Timed out waiting for $service health."
  return 1
}

wait_for_url() {
  local url="$1"
  local label="$2"
  for attempt in $(seq 1 45); do
    if python3 -c "import urllib.request; urllib.request.urlopen('${url}', timeout=3)" >/dev/null 2>&1; then
      return 0
    fi
    sleep 2
  done
  echo "Timed out waiting for ${label}: ${url}"
  return 1
}

wait_for_service_health postgres
wait_for_service_health redis

BACKUP_FILE="backups/pre-${TAG:0:12}-$(date +%Y%m%d-%H%M%S).dump"
"${COMPOSE[@]}" exec -T postgres \
  sh -lc 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' \
  > "$BACKUP_FILE"
test -s "$BACKUP_FILE"

find backups -maxdepth 1 -type f -name 'pre-*.dump' -printf '%T@ %p\n' \
  | sort -nr | tail -n +4 | cut -d' ' -f2- \
  | xargs -r rm -f --

PREVIOUS_TAG="$(cat .last_successful_tag 2>/dev/null || true)"
if [[ -n "$PREVIOUS_TAG" && "$PREVIOUS_TAG" != "$TAG" ]]; then
  printf '%s\n' "$PREVIOUS_TAG" > .previous_successful_tag
fi

echo "Database revisions before upgrade:"
"${COMPOSE[@]}" run --rm --no-deps api alembic current
echo "Applying Alembic migrations for ${TAG}..."
"${COMPOSE[@]}" run --rm --no-deps api alembic upgrade head
"${COMPOSE[@]}" run --rm --no-deps api alembic current

"${COMPOSE[@]}" up -d --remove-orphans api knowledge-worker chat-import-worker wecom-worker runtime-manager console

if ! wait_for_service_health api; then
  echo "Deployment failed. Previous application tag: ${PREVIOUS_TAG:-none}"
  echo "Database backup retained at: ${BACKUP_FILE}"
  exit 1
fi
if ! wait_for_service_health console; then
  echo "Deployment failed. Previous application tag: ${PREVIOUS_TAG:-none}"
  echo "Database backup retained at: ${BACKUP_FILE}"
  exit 1
fi
if ! wait_for_service_health knowledge-worker; then
  echo "Knowledge Worker failed its health check."
  echo "Database backup retained at: ${BACKUP_FILE}"
  exit 1
fi
if ! wait_for_service_health chat-import-worker; then
  echo "Chat Import Worker failed its health check."
  echo "Database backup retained at: ${BACKUP_FILE}"
  exit 1
fi
if ! wait_for_service_health runtime-manager; then
  echo "Runtime Manager failed its health check."
  echo "Database backup retained at: ${BACKUP_FILE}"
  exit 1
fi

wait_for_service_health wecom-worker

wait_for_url "http://127.0.0.1:18082/health/ready" "API"
wait_for_url "http://127.0.0.1:18083/healthz" "Console"

python3 - <<'PY'
import json
from urllib.request import urlopen

with urlopen("http://127.0.0.1:18082/openapi.json", timeout=10) as response:
    paths = json.load(response)["paths"]
for path, method in (
    ("/inbox/settings", "put"),
    ("/inbox/conversations", "get"),
    ("/inbox/conversations/{cid}/messages", "get"),
    ("/v1/chat/completions", "post"),
):
    if method not in paths.get(path, {}):
        raise SystemExit(f"Missing deployed chat operation: {method.upper()} {path}")
print("Verified deployed chat, recording settings, conversation list and message history.")
PY

printf '%s\n' "$TAG" > .last_successful_tag.tmp
mv .last_successful_tag.tmp .last_successful_tag
ln -sfn "$release" .current-images.env

echo "Deployment successful: ${TAG}"
echo "Database backup: ${BACKUP_FILE}"
