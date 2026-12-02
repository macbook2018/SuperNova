#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

TAG="${1:-}"
if [[ ! "$TAG" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Usage: ./deploy-staging.sh <40-character-git-commit-sha>"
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
mkdir -p backups releases
release="releases/$TAG.env"
repository=macbook201808/supernova
if [[ $# == 4 ]]; then
  for digest in "${@:2}"; do
    [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "Invalid registry digest"; exit 2; }
  done
  release_tmp="$(mktemp releases/.images.XXXXXXXX)"
  printf 'SUPERNOVA_API_IMAGE=%s@%s\nSUPERNOVA_CONSOLE_IMAGE=%s@%s\nSUPERNOVA_ASTRBOT_RUNTIME_IMAGE=%s@%s\n' \
    "$repository" "$2" "$repository" "$3" "$repository" "$4" > "$release_tmp"
  if [[ -e "$release" ]]; then
    if ! cmp -s "$release" "$release_tmp"; then
      echo "This commit already has a release. Reusing the original tested image digests."
    fi
    rm -f "$release_tmp"
  else
    mv "$release_tmp" "$release"
  fi
elif [[ $# != 1 || ! -f "$release" ]]; then
  echo "Provide the CI registry digests for API, Console and AstrBot on first deployment."
  exit 2
fi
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

printf '%s\n' "$TAG" > .last_successful_tag.tmp
mv .last_successful_tag.tmp .last_successful_tag
ln -sfn "$release" .current-images.env

echo "Deployment successful: ${TAG}"
echo "Database backup: ${BACKUP_FILE}"
