#!/usr/bin/env bash
# Local synthetic only. Run after migrations, SQL cache table, and runtime grants.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${DATABASE_URL:?migration URL required}"
: "${RUNTIME_DATABASE_URL:?runtime URL required}"
: "${CALENDAR_RACE_API_URL:=http://127.0.0.1:8552}"
test "${CALENDAR_RACE_SYNTHETIC:-}" = 1
export CALENDAR_RACE_API_URL
export ALLOW_OUTBOUND_EMAIL=0 IDENTITY_EMAIL_ENABLED=0 COMMUNICATIONS_OUTBOUND_ENABLED=0
# Validate before opening a connection or accepting a deployment target.
bind=$(python - <<'PY'
import os
from urllib.parse import urlsplit
a,b,u = (urlsplit(os.environ[k]) for k in ("DATABASE_URL","RUNTIME_DATABASE_URL","CALENDAR_RACE_API_URL"))
named = lambda p: p == "/stage3_business" or p.startswith("/allmanager_synthetic_")
if not (
    a.scheme == b.scheme == "postgresql"
    and all(p.hostname in {"127.0.0.1","localhost"} and p.port and not (p.query or p.fragment) for p in (a,b))
    and named(a.path) and (a.hostname,a.port,a.path)==(b.hostname,b.port,b.path)
    and u.scheme=="http" and u.hostname=="127.0.0.1" and u.port
    and not any((u.username,u.password,u.path,u.query,u.fragment))
):
    raise SystemExit("Only an explicitly named local synthetic database and loopback API are allowed.")
print(f"{u.hostname}:{u.port}")
PY
)
runtime_log=$(mktemp)
cleanup(){ if [[ -n "${pid:-}" ]]; then kill "$pid" 2>/dev/null || true; wait "$pid" || true; fi; }
trap cleanup EXIT
DATABASE_URL="$RUNTIME_DATABASE_URL" python manage.py check_runtime_db
DATABASE_URL="$RUNTIME_DATABASE_URL" REQUIRE_RESTRICTED_RUNTIME_DB=1 gunicorn config.wsgi:application --bind "$bind" \
    --workers 4 --threads 16 --backlog 256 --timeout 65 --error-logfile "$runtime_log" &
pid=$!
for ((i=1;i<=20;i++)); do
  if curl -fsS --noproxy '*' "$CALENDAR_RACE_API_URL/ready/" >/dev/null; then break; fi
  if ! kill -0 "$pid" || ((i==20)); then echo "Isolated Gunicorn did not become ready." >&2; exit 1; fi
  sleep 1
done
python scripts/check-calendar-concurrency.py
python scripts/stage7-analytics-profile.py
