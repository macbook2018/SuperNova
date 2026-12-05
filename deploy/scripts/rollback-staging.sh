#!/usr/bin/env bash
set -Eeuo pipefail

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR"

TAG="${1:-}"
if [[ -z "$TAG" && -f .previous_successful_tag ]]; then
  TAG="$(cat .previous_successful_tag)"
fi
if [[ ! "$TAG" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Usage: ./rollback-staging.sh <40-character-git-commit-sha>"
  echo "Or ensure .previous_successful_tag exists."
  exit 2
fi
if [[ ! -f .env ]]; then
  echo "Missing .env."
  exit 1
fi

exec 9>"$APP_DIR/.deploy-staging.lock"
flock -w 1200 9 || { echo "Timed out waiting for the staging deployment lock."; exit 75; }
chmod 600 .env
export SUPERNOVA_IMAGE_TAG="$TAG"
COMPOSE=(docker compose --project-name supernova-staging --env-file .env)
services=(api knowledge-worker chat-import-worker console)
release="releases/$TAG.env"
api_image="macbook201808/supernova:api-$TAG"

if [[ -f "$release" ]]; then
  COMPOSE+=(--env-file "$release")
  services+=(runtime-manager)
  api_image="$(sed -n 's/^SUPERNOVA_API_IMAGE=//p' "$release")"
  while IFS='=' read -r _ image; do
    docker image inspect "$image" >/dev/null || { echo "Missing rollback image $image"; exit 1; }
  done < "$release"
else
  # Older Phase 6 releases have no digest file or Runtime Manager.
  for name in api console; do
    docker image inspect "macbook201808/supernova:$name-$TAG" >/dev/null
  done
fi
COMPOSE+=(-f compose.staging.yaml)
has_wecom="$(docker run --pull never --rm --network none --entrypoint python "$api_image" -c \
  'import importlib.util; print("yes" if importlib.util.find_spec("app.wecom") else "no")')"
if [[ "$has_wecom" == no ]]; then
  # Earlier gateways treat every valid API key as a general tenant key, even for
  # stopped channels. Preserve the restrictions on issued WeXTool credentials.
  live_channel_keys="$("${COMPOSE[@]}" exec -T postgres sh -c \
    'exec psql -qtA -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT to_regclass('public.channel_accounts') IS NOT NULL AS has_channels \gset
\if :has_channels
SELECT count(*) FROM channel_accounts AS c JOIN api_keys AS k ON k.id = c.api_key_id
WHERE c.platform = 'wechat' AND k.status = 'active' AND (k.expires_at IS NULL OR k.expires_at > now());
\else
SELECT 0;
\endif
SQL
  )"
  if [[ "$live_channel_keys" != 0 ]]; then
    echo "Revoke the active personal WeChat channel keys before rolling back to a gateway without channel bindings."
    exit 1
  fi
elif [[ "$has_wecom" != yes ]]; then
  echo "Could not determine whether the target API supports channels."
  exit 1
fi

if [[ ! -f "$release" ]]; then
  # Drain using the Phase 7 application before rolling back its control plane.
  active_bots="$("${COMPOSE[@]}" exec -T postgres sh -c \
    'exec psql -qtA -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' <<'SQL'
SELECT to_regclass('public.bot_instances') IS NOT NULL AS migrated \gset
\if :migrated
SELECT count(*) FROM bot_instances WHERE desired_state <> 'stopped' OR actual_state NOT IN ('pending', 'stopped');
\else
SELECT 0;
\endif
SQL
  )"
  if [[ "$active_bots" != 0 ]]; then
    echo "Stop Phase 7 instances before rolling back to a release without a Runtime Manager."
    exit 1
  fi
  "${COMPOSE[@]}" stop runtime-manager
fi

if [[ "$has_wecom" == yes ]]; then
  services+=(wecom-worker)
else
  "${COMPOSE[@]}" stop wecom-worker
fi
"${COMPOSE[@]}" up --pull never -d "${services[@]}"

for attempt in $(seq 1 45); do
  if python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18082/health/ready', timeout=3)" >/dev/null 2>&1 \
    && python3 -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:18083/healthz', timeout=3)" >/dev/null 2>&1; then
    if [[ "$has_wecom" == yes ]]; then
      worker_id="$("${COMPOSE[@]}" ps -q wecom-worker)"
      if [[ -z "$worker_id" || "$(docker inspect -f '{{.State.Health.Status}}' "$worker_id")" != healthy ]]; then
        sleep 2
        continue
      fi
    fi
    if [[ -f "$release" ]]; then
      manager_id="$("${COMPOSE[@]}" ps -q runtime-manager)"
      if [[ "$(docker inspect -f '{{.State.Health.Status}}' "$manager_id")" != healthy ]]; then
        sleep 2
        continue
      fi
      ln -sfn "$release" .current-images.env
    else
      rm -f .current-images.env
    fi
    previous="$(cat .last_successful_tag 2>/dev/null || true)"
    if [[ -n "$previous" && "$previous" != "$TAG" ]]; then
      printf '%s\n' "$previous" > .previous_successful_tag
    fi
    printf '%s\n' "$TAG" > .last_successful_tag.tmp
    mv .last_successful_tag.tmp .last_successful_tag
    echo "Application containers rolled back to ${TAG}."
    echo "Database schema/data were NOT rolled back. Verify backward compatibility."
    exit 0
  fi
  sleep 2
done

echo "Rollback image health check failed. Inspect Docker logs."
exit 1
