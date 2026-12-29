#!/usr/bin/env bash
# Deploy a CI-verified, merged main commit without changing the dirty live checkout.
set -euo pipefail
LIVE_DIR="$(realpath "${1:-/opt/hilalmarkets}")"
ENV_FILE="$LIVE_DIR/.env.production"
REPO="AmroElzeiny/hilalmarkets"
for command in gh git docker python3 curl; do command -v "$command" >/dev/null; done
test -f "$ENV_FILE"
test "$(gh pr view 1 -R "$REPO" --json state --jq .state)" = "MERGED" || {
    echo "PR #1 must pass CI and be merged before deployment." >&2; exit 1;
}
git -C "$LIVE_DIR" fetch origin main
REVISION="$(git -C "$LIVE_DIR" rev-parse origin/main)"
gh api "repos/$REPO/commits/$REVISION/check-runs" > /tmp/hm-release-checks.json
python3 - /tmp/hm-release-checks.json <<'PY'
import json, sys
runs = json.load(open(sys.argv[1]))["check_runs"]
for name in ("backend-quality", "browser", "dependency-and-secret-scan", "container-scan"):
    matches = [r for r in runs if r["name"] == name and r["app"]["slug"] == "github-actions"]
    if not matches or max(matches, key=lambda r: r["id"])["conclusion"] != "success":
        raise SystemExit("Release gate is not green: " + name)
PY
RELEASE_DIR="/root/hilalmarkets-releases/$REVISION"
source "$LIVE_DIR/deploy/resource_guard.sh"
DOCKER_ROOT="$(docker info -f '{{.DockerRootDir}}')"
disk_require_free 5 /root "$DOCKER_ROOT"
mkdir -p "$RELEASE_DIR"
git -C "$LIVE_DIR" archive "$REVISION" | tar -x -C "$RELEASE_DIR"
export TRACEDGE_ENV_FILE="$ENV_FILE"
BASE=(docker compose --project-directory "$LIVE_DIR" --env-file "$ENV_FILE"
      -f "$LIVE_DIR/docker-compose.prod.yml")
API_ID="$("${BASE[@]}" ps -q api)"
DB_ID="$("${BASE[@]}" ps -q db)"
test -n "$API_ID" && test -n "$DB_ID"
PROJECT="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$API_ID")"
test -n "$PROJECT"
python3 - "$RELEASE_DIR" "$LIVE_DIR" "$PROJECT" "$REVISION" <<'PY'
import json, pathlib, sys
release, live, project, revision = sys.argv[1:]
services = {name: {
    "image": f"{project}-release:{revision}",
    "build": {"context": release, "args": {"INSTALL_CHROMIUM": "false"}},
    "labels": {"org.opencontainers.image.revision": revision},
} for name in ("api", "worker", "scheduler")}
services["caddy"] = {"volumes": [live + "/deploy/Caddyfile:/etc/caddy/Caddyfile:ro"]}
pathlib.Path(release, "release.compose.json").write_text(json.dumps({"services": services}))
PY
COMPOSE=(docker compose --project-directory "$LIVE_DIR" --env-file "$ENV_FILE" -p "$PROJECT"
         -f "$RELEASE_DIR/docker-compose.prod.yml" -f "$RELEASE_DIR/release.compose.json")
SELECTED_VOLUME="$("${COMPOSE[@]}" config --format json | python3 -c \
    'import json,sys; print(json.load(sys.stdin)["volumes"]["postgres_data"]["name"])')"
LIVE_VOLUME="$(docker inspect --format '{{range .Mounts}}{{if eq .Destination "/var/lib/postgresql/data"}}{{.Name}}{{end}}{{end}}' "$DB_ID")"
test -n "$LIVE_VOLUME" && test "$LIVE_VOLUME" = "$SELECTED_VOLUME" || {
    echo "Database volume mismatch. Nothing deployed." >&2; exit 1;
}
"${COMPOSE[@]}" build api
umask 077
BACKUP_DIR="/root/hilalmarkets-backups"
mkdir -p "$BACKUP_DIR"
BACKUP="$BACKUP_DIR/pre-release-$(date -u +%Y%m%dT%H%M%SZ).dump"
"${BASE[@]}" exec -T db sh -c \
    'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$BACKUP"
test -s "$BACKUP"
"${COMPOSE[@]}" stop -t 30 scheduler worker
"${COMPOSE[@]}" run --rm --no-deps api alembic upgrade head
"${COMPOSE[@]}" run --rm --no-deps api python scripts/delete_pending_system_brain_cases.py
"${COMPOSE[@]}" run --rm --no-deps api python scripts/delete_pending_system_brain_cases.py --execute
"${COMPOSE[@]}" up -d --no-deps --wait api
EDITORIAL_READY=1
if ! "${COMPOSE[@]}" run --rm --no-deps api python scripts/commission_editorial.py --enable; then
    EDITORIAL_READY=0
    "${COMPOSE[@]}" run --rm --no-deps api python scripts/commission_editorial.py --pause
    echo "Go preflight failed. Editorial is paused; customer workers will still start." >&2
fi
"${COMPOSE[@]}" up -d --no-deps --wait worker scheduler
"${COMPOSE[@]}" exec -T api python scripts/verify_requested_release.py
curl --fail --silent --show-error https://hilalmarkets.com/blog > /dev/null
"${COMPOSE[@]}" ps
echo "Deployed $REVISION. Database backup: $BACKUP"
echo "Use the release Compose files in $RELEASE_DIR for future container commands."
test "$EDITORIAL_READY" = 1
