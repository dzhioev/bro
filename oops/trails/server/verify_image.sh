#!/usr/bin/env -S bash -e
source "$(bro-shell-dir)/prelude.sh"

REPO_ROOT="$HERE/../../.."
cd "$REPO_ROOT"

source "$(bro-oops-dir)/deploy_lib.sh"
source "$(bro-shell-dir)/docker_smoke_test.sh" docker prepare_image_build

smoke_build oops/trails/server/Dockerfile

smoke_directory="$(mktemp -d)"
network="$_SMOKE_IMAGE-network"
postgres="$_SMOKE_IMAGE-postgres"
missing="$_SMOKE_IMAGE-missing"
cleanup() {
  docker rm -f "$missing" >/dev/null 2>&1 || true
  _smoke_cleanup
  docker rm --force --volumes "$postgres" >/dev/null 2>&1 || true
  docker network rm "$network" >/dev/null 2>&1 || true
  rm -rf "$smoke_directory"
}
trap cleanup EXIT

docker network create "$network" >/dev/null
docker run --detach --name "$postgres" --network "$network" --network-alias postgres \
  --env POSTGRES_PASSWORD=smoke-password --env POSTGRES_DB=trails \
  --health-cmd 'pg_isready -h 127.0.0.1 -U postgres -d trails' \
  --health-interval 1s --health-timeout 2s --health-retries 30 public.ecr.aws/docker/library/postgres:17 >/dev/null

for _ in {1..45}; do
  status="$(docker inspect --format '{{.State.Health.Status}}' "$postgres")"
  if [ "$status" = healthy ] || [ "$status" = unhealthy ]; then
    break
  fi
  sleep 1
done
if [ "$status" != healthy ]; then
  log ERROR 'PostgreSQL container failed to become ready'
  docker logs "$postgres" >&2
  exit 1
fi

mkdir "$smoke_directory/creds"
printf '%s\n' '{}' >"$smoke_directory/creds.json"
docker run --rm --interactive --network "$network" --entrypoint python \
  --env 'TRAILS_POSTGRES_DSN=host=postgres dbname=trails user=postgres password=smoke-password sslmode=disable' \
  "$_SMOKE_IMAGE" - <"$HERE/provision_local.py" >"$smoke_directory/creds/trails.cred"
printf '%s\n' \
  '{"tokens": {"smoke": {"token": "test-token", "permissions": ["read", "write", "admin"]}}}' \
  >"$smoke_directory/creds/trails_tokens.cred"

smoke_copy "$smoke_directory/creds.json" /app/.configs/creds.json
smoke_copy "$smoke_directory/creds" /app/.configs/creds
smoke_copy oops/trails/server/image_cases.json /app/image_cases.json
smoke_copy oops/trails/server/verify_routes.py /app/verify_routes.py
smoke_start 8004 --network "$network"

smoke_await /health
smoke_assert_status /health 200
smoke_assert_status /v1/trails 401
smoke_assert_status /v1/trails/anything 401 -H 'Authorization: Bearer wrong'
smoke_assert_status /v1/trails 200 -H 'Authorization: Bearer test-token'
smoke_assert_status /v2/list 200 -H 'Authorization: Bearer test-token' \
  -H 'Content-Type: application/json' --data '{"limit":1}'
docker exec "$_SMOKE_CID" python /app/verify_routes.py \
  http://127.0.0.1:8004 test-token /app/image_cases.json

missing_status=0
timeout 30s docker run --rm --name "$missing" --user root --entrypoint python "$_SMOKE_IMAGE" -c '
import importlib.metadata
import os
import subprocess

entry = next(entry for entry in importlib.metadata.entry_points(group="bro.trail_projectors") if entry.name == "claude")
subprocess.run(["uv", "pip", "uninstall", "--system", entry.dist.name], check=True)
os.execvp("trails-server", ["trails-server", "--entries", "/app/entries.json"])
' >"$smoke_directory/missing-entry.log" 2>&1 || missing_status=$?
if [ "$missing_status" -ne 1 ]; then
  cat "$smoke_directory/missing-entry.log" >&2
  log ERROR "expected startup failure, got status $missing_status"
  exit 1
fi
if ! grep -qF 'cannot serve bro.trail_projectors:claude' "$smoke_directory/missing-entry.log"; then
  cat "$smoke_directory/missing-entry.log" >&2
  log ERROR 'expected the startup failure to name the missing bro.trail_projectors:claude entry'
  exit 1
fi

log INFO 'verification passed'
