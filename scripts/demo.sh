#!/usr/bin/env bash
# One-command local demo:  npm run demo   (or: bash scripts/demo.sh)
# Everything runs against a LOCAL PostgreSQL database and spare ports; the team's Neon database is never used.
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$PWD
PY=${PYTHON_BIN:-.venv/bin/python}
DB=${DEMO_DB:-retailpulse_demo}
API_PORT=${DEMO_API_PORT:-8021}
WEB_PORT=${DEMO_WEB_PORT:-3010}

say() { printf '\033[1m%s\033[0m\n' "$*"; }
die() { printf '\033[31m%s\033[0m\n' "$*" >&2; exit 1; }

[ -x "$PY" ] || die "Python venv not found at $PY (create it: python3 -m venv .venv && .venv/bin/pip install -r backend/requirements.txt)"
[ -d node_modules/next ] || die "Run 'npm ci' first."
command -v psql >/dev/null || die "psql not found; install PostgreSQL."
psql -d postgres -Atc 'select 1' >/dev/null 2>&1 || die "Local PostgreSQL is not reachable. Start it: sudo service postgresql start"
for port in "$API_PORT" "$WEB_PORT"; do
  if ss -ltn 2>/dev/null | awk '{print $4}' | grep -Eq "[:.]$port$"; then die "Port $port is already in use (set DEMO_API_PORT / DEMO_WEB_PORT to change)."; fi
done

# Local-only configuration. These values are for this machine's demo database and mean nothing elsewhere.
export DATABASE_URL="postgresql:///$DB"
export RETAILPULSE_STORE_ID=store-1
export RETAILPULSE_DEV_DEFAULTS=1
export RETAILPULSE_INTERNAL_SECRET=local-demo-internal-secret-4f9c2a71d8b3e650
export RETAILPULSE_SESSION_SECRET=local-demo-session-secret-91e0b7c4a2d5f368
export RETAILPULSE_ASK_ENABLED=1
export RETAILPULSE_ANALYTICS_CONFIG="$ROOT/data/outputs/demo/analytics.json"
export RETAILPULSE_SERVICE_URL="http://127.0.0.1:$API_PORT"
export PYTHONPATH=$ROOT PYTHONUNBUFFERED=1 NEXT_TELEMETRY_DISABLED=1 NEXT_DIST_DIR=.next-demo

psql -d postgres -Atc "select 1 from pg_database where datname='$DB'" | grep -q 1 || { say "Creating local database $DB"; createdb "$DB"; }
say "Preparing demo data"
"$PY" scripts/demo_setup.py

if [ ! -f frontend/.next-demo/BUILD_ID ] || [ -n "$(find frontend/src frontend/next.config.ts package.json -newer frontend/.next-demo/BUILD_ID -print -quit)" ]; then
  say "Building the frontend (first run only, 1-3 min; needs internet for fonts)"
  node node_modules/next/dist/bin/next build frontend >/tmp/retailpulse-demo-build.log 2>&1 || { tail -30 /tmp/retailpulse-demo-build.log; die "Frontend build failed"; }
fi

LOGS=$(mktemp -d)
cleanup() { trap - EXIT INT TERM; kill "${PIDS[@]}" 2>/dev/null || true; wait 2>/dev/null || true; }
PIDS=()
trap cleanup EXIT INT TERM
"$PY" -m uvicorn backend.app:app --host 127.0.0.1 --port "$API_PORT" >"$LOGS/api.log" 2>&1 & PIDS+=($!)
node node_modules/next/dist/bin/next start frontend -p "$WEB_PORT" >"$LOGS/web.log" 2>&1 & PIDS+=($!)

for i in $(seq 1 60); do
  curl -fsS "http://127.0.0.1:$API_PORT/health" >/dev/null 2>&1 && curl -fsS -o /dev/null "http://127.0.0.1:$WEB_PORT/login" 2>&1 && break
  sleep 1
  [ "$i" = 60 ] && { tail -20 "$LOGS"/*.log; die "Servers did not come up"; }
done

URL="http://localhost:$WEB_PORT"
cat <<BANNER

$(say "RetailPulse demo is running: $URL")
  Manager   manager@retailpulse.local   password 000000
  Employee  employee@retailpulse.local  password 000000   (open in a second window)

  Show, in this order:
   1. $URL/manager/home            dashboard + Ask (SYNTHETIC store day, labelled as such)
   2. $URL/manager/interactions    pick a recording, run it (about 1-2 min on CPU) - REAL footage
   3. $URL/manager/aisle-relay     "Replay recorded pass": alert -> dispatch -> employee task (REAL clip)
   4. $URL/employee/home           the task arriving on the employee screen
   5. $URL/manager/alerts          alert triage and dispatch outcomes

  Ctrl-C stops everything.  Logs: $LOGS
BANNER
if [ -n "${DEMO_NO_BROWSER:-}" ]; then :
elif command -v cmd.exe >/dev/null 2>&1; then cmd.exe /c start "" "$URL" >/dev/null 2>&1 || true
elif command -v xdg-open >/dev/null 2>&1; then xdg-open "$URL" >/dev/null 2>&1 || true; fi
wait
