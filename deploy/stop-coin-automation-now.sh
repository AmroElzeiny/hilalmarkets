#!/usr/bin/env bash
# Operator action: an immediate, rebuild-free shutdown, independent of GitHub CI.
set -euo pipefail
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LIVE_DIR="$(realpath "${1:-/opt/hilalmarkets}")"
OPS_DIR="${HM_OPS_DIR:-/root/hilalmarkets-ops}"
ENV_FILE="$LIVE_DIR/.env.production"
test -f "$ENV_FILE"
command -v python3 >/dev/null
mkdir -p "$OPS_DIR"
chmod 700 "$OPS_DIR"
install -m 644 "$SOURCE_DIR/deploy/coin_automation_off.py" "$OPS_DIR/coin_automation_off.py"
install -m 644 "$SOURCE_DIR/scripts/delete_pending_system_brain_cases.py" "$OPS_DIR/cleanup_cases.py"
export TRACEDGE_ENV_FILE="$ENV_FILE"
BASE=(docker compose --project-directory "$LIVE_DIR" --env-file "$ENV_FILE"
      -f "$LIVE_DIR/docker-compose.prod.yml")
API_ID="$("${BASE[@]}" ps -q api)"
test -n "$API_ID"
PROJECT="$(docker inspect --format '{{index .Config.Labels "com.docker.compose.project"}}' "$API_ID")"
test -n "$PROJECT"
python3 - "$OPS_DIR" <<'PY'
import json, pathlib, sys
root = pathlib.Path(sys.argv[1])
services = {}
for service, mode in (("worker", "worker"), ("scheduler", "beat")):
    command = ["celery", "-A", "coin_automation_off.app", mode, "--loglevel=INFO"]
    if mode == "beat":
        command += ["--schedule", "/app/beat/celerybeat-schedule"]
    services[service] = {
        "command": command,
        "volumes": [str(root / "coin_automation_off.py") + ":/app/coin_automation_off.py:ro"],
    }
(root / "coin-off.compose.json").write_text(json.dumps({"services": services}))
PY
COMPOSE=("${BASE[@]}" -p "$PROJECT" -f "$OPS_DIR/coin-off.compose.json")
umask 077
BACKUP="$OPS_DIR/pre-cleanup-$(date -u +%Y%m%dT%H%M%SZ).dump"
"${BASE[@]}" exec -T db sh -c \
    'PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$BACKUP"
test -s "$BACKUP"
# Terminate old in-flight work before letting the disabled entrypoint consume old jobs.
"${COMPOSE[@]}" stop -t 30 scheduler worker
"${COMPOSE[@]}" run --rm --no-deps -v "$OPS_DIR/cleanup_cases.py:/app/cleanup_cases.py:ro" \
    api python /app/cleanup_cases.py
"${COMPOSE[@]}" run --rm --no-deps -v "$OPS_DIR/cleanup_cases.py:/app/cleanup_cases.py:ro" \
    api python /app/cleanup_cases.py --execute
"${COMPOSE[@]}" up -d --no-deps --no-build worker scheduler
"${COMPOSE[@]}" exec -T worker python - <<'PY'
from coin_automation_off import STOPPED, app
assert not STOPPED.intersection(e["task"] for e in app.conf.beat_schedule.values())
assert all(app.tasks[name].run()["disabled"] for name in STOPPED if name in app.tasks)
assert any(e["task"] == "ai_market_monitor.schedule_due_scans" for e in app.conf.beat_schedule.values())
print("Coin automation off; customer monitor scheduling retained.")
PY
"${COMPOSE[@]}" ps worker scheduler
echo "Keep $OPS_DIR/coin-off.compose.json in Compose commands until the full release is deployed."
