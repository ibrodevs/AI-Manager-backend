#!/usr/bin/env bash
# Run only in the dedicated public pull_request job on a clean hosted runner.
set -euo pipefail
umask 077
[[ ${GITHUB_ACTIONS:-} == true && ${GITHUB_EVENT_NAME:-} == pull_request && ${STAGE7_COMPOSE_CI:-} == 1 ]]
[[ ${RUNNER_OS:-} == Linux && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
cd "$(dirname "$0")/.."
commit=$(git rev-parse HEAD)
[[ $commit =~ ^[0-9a-f]{40}$ && $commit == "${EXPECTED_STAGE7_PR_SHA:-}" ]]
private=$(mktemp -d "${RUNNER_TEMP:?}/allmanager-stage7-compose.XXXXXX")
project="stage7-ci-$(openssl rand -hex 10)"
port=18007
unset DOCKER_HOST DOCKER_CONTEXT COMPOSE_FILE COMPOSE_PROJECT_NAME   POSTGRES_PASSWORD DATABASE_MIGRATOR_PASSWORD DATABASE_RUNTIME_PASSWORD DATABASE_WORKER_PASSWORD   DJANGO_SECRET_KEY STAGE7_FRONTEND_ORIGIN STAGE7_API_PORT STAGE7_BACKEND_COMMIT   GATEWAY6_SYNTHETIC_ENABLED DEMONSTRATION_ENABLED
compose=(docker --context default compose --project-name "$project" --env-file "$private/fixture.env" -f deploy/stage7/compose.yaml)
cleanup() {
  code=$?
  trap - EXIT
  if ! "${compose[@]}" down --volumes --remove-orphans --timeout 15 >"$private/down.log" 2>&1; then
    echo "Failed to stop/remove this isolated Compose CI project."
    code=1
  fi
  find "$private" -maxdepth 1 -type f -delete
  rmdir "$private"
  exit "$code"
}
trap cleanup EXIT
{
  for secret in POSTGRES_PASSWORD DATABASE_MIGRATOR_PASSWORD DATABASE_RUNTIME_PASSWORD DATABASE_WORKER_PASSWORD DJANGO_SECRET_KEY; do
    printf '%s=%s\n' "$secret" "$(openssl rand -hex 32)"
  done
  printf 'STAGE7_FRONTEND_ORIGIN=http://127.0.0.1:13007\nSTAGE7_API_PORT=%s\nSTAGE7_BACKEND_COMMIT=%s\nGATEWAY6_SYNTHETIC_ENABLED=0\nDEMONSTRATION_ENABLED=0\n' "$port" "$commit"
} >"$private/fixture.env"

silently() {
  local name=$1; shift
  if ! "$@" >"$private/$name.log" 2>&1; then
    printf 'Failed synthetic Compose step: %s\n' "$name"
    python3 - "$private/$name.log" <<'PYFAIL'
import sys
s=open(sys.argv[1],errors="replace").read().lower()
# Only fixed reason enums; never emit application output, environment or build logs.
for pattern,reason in [("manifest unknown","registry tag not available"),("not found: manifest","registry tag not available"),
                       ("pull rate limit","registry quota"),("toomanyrequests","registry quota"),
                       ("dependency failed to start","stack dependency or health check"),
                       ("failed to solve","image build or external dependency"),("connection refused","connection not ready"),
                       ("assertionerror","postcondition mismatch"),("permission denied","permission boundary"),
                       ("does not exist","missing expected resource"),("timed out","startup deadline")]:
    if pattern in s: print("Classified synthetic CI failure:",reason); break
PYFAIL
    exit 1
  fi
}

wait_healthy() {
  local id count status
  id=$("${compose[@]}" ps -q "$1" 2>/dev/null)
  [[ -n $id ]]
  for ((count=0; count<90; count++)); do
    status=$(docker --context default inspect -f '{{.State.Health.Status}}' "$id" 2>/dev/null || :)
    [[ $status == healthy ]] && return
    sleep 2
  done
  printf 'Dependency failed Compose health check: %s\n' "$1"
  exit 1
}

wait_ready() {
  local phase=$1 http=000 n
  for ((n=0; n<45; n++)); do
    if http=$(curl --silent --max-time 3 --noproxy '*' --header 'Accept: application/json' \
      --output "$private/ready.json" --write-out '%{http_code}' "http://127.0.0.1:$port/ready/") &&
      [[ "$http" == 200 ]]; then break; fi
    sleep 2
  done
  python3 - "$phase" "$http" "$commit" "$private/ready.json" <<'PYTHON'
import json,re,sys
phase,http,expected,path=sys.argv[1:]
http=http if re.fullmatch(r"[0-9]{3}", http) else "000"
try:
    with open(path) as stream: mark=json.load(stream)
except (OSError, ValueError):
    mark={}
if not isinstance(mark,dict): mark={}
checks=mark.get("checks")
required={"database","tenantDatabase","cache","releaseIdentity"}
good={key for key in required if isinstance(checks,dict) and checks.get(key)=="ok"}
marker=mark.get("backendCommit")==expected
ready=mark.get("status")=="ready"
providers_off=mark.get("audioStorageEnabled") is False and mark.get("providersConfigured") is False
print(f"{phase}: loopback ingress HTTP {http}; JSON object: {bool(mark)}; readiness: {ready}; " +
      f"SHA match: {marker}; checks OK: {','.join(sorted(good)) or 'none'}; providers off: {providers_off}.")
if not (http=="200" and ready and marker and good==required and providers_off):
    raise SystemExit("Host-loopback readiness or exact pull-request release marker failed.")
PYTHON
}

silently compose_config "${compose[@]}" config --quiet
silently start_stack "${compose[@]}" up --build --detach --wait --wait-timeout 175
for svc in db redis api worker retention; do wait_healthy "$svc"; done
echo "Initial internal DB, Redis, API, worker and retention checks healthy."
wait_ready initial
silently restricted_runtime "${compose[@]}" exec -T api python manage.py check_runtime_db
silently restricted_worker "${compose[@]}" exec -T worker python manage.py check_runtime_db
silently worker_heartbeat "${compose[@]}" exec -T worker python manage.py stage7_probe --heartbeat-only

fixture=$(openssl rand -hex 16)
witness() {
  "${compose[@]}" exec -T -e CI_WITNESS="$fixture" -e CI_WITNESS_STAGE="$1" api python - <<'PY'
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE","config.settings")
import django
django.setup()
from datetime import timedelta
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.sessions.models import Session
from django.utils import timezone
from django.core.cache import cache
from django.db import connection

with connection.cursor() as cur:
    cur.execute("SELECT current_user, rolsuper, rolbypassrls, rolcreaterole, rolcreatedb FROM pg_roles WHERE rolname=current_user")
    assert cur.fetchone()==("allmanager_runtime",False,False,False,False)
    cur.execute("SHOW server_version_num")
    assert cur.fetchone()[0].startswith("160016")
sample=os.environ["CI_WITNESS"]
session=SessionStore(session_key=sample)
from django.core.cache import caches
assert caches["default"].__class__.__name__=="RedisCache"
if os.environ["CI_WITNESS_STAGE"]=="set":
    # SessionStore.load() rotates a deliberately unknown key. Persist this isolated
    # non-authentication fixture under its explicit key using the real session codec.
    Session.objects.create(session_key=sample, session_data=SessionStore().encode({"synthetic_ci_witness":sample}),
                           expire_date=timezone.now()+timedelta(minutes=30))
    cache.set("compose-ci-witness",sample,timeout=1800)
assert session.load().get("synthetic_ci_witness")==sample
assert cache.get("compose-ci-witness")==sample
PY
}
silently write_witness witness set
silently actual_redis_key bash -c '[[ "$("$@" redis-cli -n 1 EXISTS stage7-staging:1:compose-ci-witness)" == 1 ]]' -- "${compose[@]}" exec -T redis
silently redis_version bash -c '[[ "$("$@" redis-cli --raw INFO server | tr -d "\r" | grep "^redis_version:")" == "redis_version:7.4.12" ]]' -- "${compose[@]}" exec -T redis

silently stop_dependents "${compose[@]}" stop --timeout 15 ingress worker api retention
silently restart_durable "${compose[@]}" restart --timeout 15 db redis
wait_healthy db
wait_healthy redis
# Poll until service readiness rather than treating startup or an old pulse as proof.
pulse_floor="$(python3 -c 'from datetime import datetime, timezone; print(datetime.now(timezone.utc).isoformat())')"
silently start_dependents "${compose[@]}" start api worker retention
wait_healthy api
wait_healthy worker
wait_healthy retention
echo "After restart, internal DB, Redis, API, worker and retention checks healthy."
silently restart_ingress "${compose[@]}" start ingress
wait_ready restarted
silently persisted_witness witness get
silently fresh_heartbeat "${compose[@]}" exec -T -e CI_PULSE_FLOOR="$pulse_floor" worker python - <<'PY'
import os,time
from datetime import datetime
os.environ.setdefault("DJANGO_SETTINGS_MODULE","config.settings")
import django
django.setup()
from core.communications.models_delivery import CommunicationsWorkerHeartbeat
floor=datetime.fromisoformat(os.environ["CI_PULSE_FLOOR"])
for _ in range(35):
    hb=CommunicationsWorkerHeartbeat.objects.get(name="communications")
    if hb.checked_at>floor and hb.failed_count==0:
        break
    time.sleep(1)
else:
    raise SystemExit("No fresh healthy worker heartbeat after restart.")
PY
echo "Synthetic Compose verified exact SHA, restricted role, Redis + PostgreSQL restart persistence and fresh worker heartbeat."
