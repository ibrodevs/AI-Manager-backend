#!/bin/bash
# Local voice stand without Docker: PostgreSQL with separate roles, Redis, SeaweedFS, LiveKit, LiveKit SIP,
# Django, Celery and the voice worker in TEST MODE (tones instead of speech). Nothing is public or paid.
#
#   scripts/voice-local.sh up | down | status | smoke [args] | reset
#
# macOS: brew install postgresql@16 redis livekit pjproject seaweedfs go pkgconf opus opusfile libsoxr
#        scripts/build-livekit-sip.sh        # LiveKit publishes this service only as a Docker image
# Optional: ASTERISK_BIN=/path/to/asterisk puts the PBX of the production route in front of LiveKit SIP,
# with the same deploy/voice/asterisk configuration. Without it phones talk to livekit-sip directly.
# State lives in $VOICE_LOCAL_DIR (default .voice-local, not in Git).
set -euo pipefail
cd "$(dirname "$0")/.."
ROOT=$PWD
D=${VOICE_LOCAL_DIR:-$ROOT/.voice-local}
mkdir -p "$D/log" "$D/pid"
PY=${VOICE_PYTHON:-$ROOT/.venv/bin/python}
PG=${PG_BIN:-$(command -v pg_ctl >/dev/null && dirname "$(command -v pg_ctl)" || echo /opt/homebrew/opt/postgresql@16/bin)}
SIP_BIN=${LIVEKIT_SIP_BIN:-$D/livekit-sip}
IP=${VOICE_LOCAL_IP:-$(ipconfig getifaddr en0 2>/dev/null || hostname -I 2>/dev/null | awk '{print $1}')}

if [ ! -f "$D/secrets.env" ]; then
  umask 077
  "$PY" - > "$D/secrets.env" <<'PY'
import json, secrets
s = lambda: secrets.token_hex(24)
gw = s()
for name in ("POSTGRES_PASSWORD", "DATABASE_MIGRATOR_PASSWORD", "DATABASE_RUNTIME_PASSWORD", "DATABASE_WORKER_PASSWORD",
             "DJANGO_SECRET_KEY", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY", "LIVEKIT_API_SECRET", "VOICE_SIP_PASSWORD"):
    print(f"{name}={s()}")
print(f"VOICE_SERVICE_KEYS_JSON='{json.dumps({'gateway-1': gw})}'")
PY
fi
set -a; . "$D/secrets.env"; set +a

export PGHOST=127.0.0.1 PGPORT=${VOICE_PG_PORT:-55433}
export DJANGO_DEBUG=1 DJANGO_ALLOWED_HOSTS=127.0.0.1,localhost
export REDIS_URL=redis://127.0.0.1:16379/0 CACHE_URL=redis://127.0.0.1:16379/1
export AUDIO_STORAGE_ENABLED=1 S3_ENDPOINT_URL=http://127.0.0.1:18333 S3_BUCKET=allmanager-recordings S3_REGION=us-east-1
export AI_PRIMARY_PROVIDER=${AI_PRIMARY_PROVIDER:-offline_test} AI_OFFLINE_TEST_MODE=${AI_OFFLINE_TEST_MODE:-1} VOICE_TRANSFER_TIMEOUT_S=${VOICE_TRANSFER_TIMEOUT_S:-6}
export API_READ_RATE=6000/minute
export LIVEKIT_PUBLIC_URL=ws://127.0.0.1:17880 LIVEKIT_URL=ws://127.0.0.1:17880 LIVEKIT_API_KEY=devkey
export VOICE_DJANGO_URL=http://127.0.0.1:${VOICE_API_PORT:-18000} VOICE_SERVICE_KEY_ID=gateway-1 VOICE_TRUNK_ID=local-trunk
export VOICE_DATA_DIR=$D/voice VOICE_HTTP_PORT=18090 VOICE_INSTANCE_ID=local VOICE_VAD=energy
export VOICE_STT_PROVIDER=${VOICE_STT_PROVIDER:-test} VOICE_TTS_PROVIDER=${VOICE_TTS_PROVIDER:-test}
export VOICE_SILENCE_PROMPT_S=${VOICE_SILENCE_PROMPT_S:-3}
export VOICE_SIP_HEALTH_URL=http://127.0.0.1:18091 VOICE_SIP_USERNAME=pbx VOICE_OUTBOUND_ADDRESS=$IP:15080
# Smoke test phones: where they call, their own address, and the port on which the staff phone listens.
if [ -n "${ASTERISK_BIN:-}" ]; then
  export VOICE_LOCAL_SIP=127.0.0.1:15080 VOICE_LOCAL_IP=127.0.0.1 VOICE_STAFF_PORT=15090
else
  export VOICE_LOCAL_SIP=$IP:15060 VOICE_LOCAL_IP=$IP VOICE_STAFF_PORT=15080
fi
db() { echo "postgresql://allmanager_$1:$2@127.0.0.1:$PGPORT/allmanager"; }
RUNTIME_DB=$(db runtime "$DATABASE_RUNTIME_PASSWORD"); WORKER_DB=$(db worker "$DATABASE_WORKER_PASSWORD")
MIGRATOR_DB=$(db migrator "$DATABASE_MIGRATOR_PASSWORD"); BOOTSTRAP_DB=postgresql://allmanager_bootstrap:$POSTGRES_PASSWORD@127.0.0.1:$PGPORT/allmanager

alive() { [ -f "$D/pid/$1" ] && kill -0 "$(cat "$D/pid/$1")" 2>/dev/null; }
start() { # name, command...
  local name=$1; shift
  alive "$name" && return
  nohup "$@" >> "$D/log/$name.log" 2>&1 < /dev/null &
  echo $! > "$D/pid/$name"
}
stop() { alive "$1" && { kill "$(cat "$D/pid/$1")"; for _ in $(seq 60); do alive "$1" || break; sleep 0.5; done; ! alive "$1" || kill -9 "$(cat "$D/pid/$1")"; }; rm -f "$D/pid/$1"; }
wait_for() { # name, command...
  local name=$1; shift
  for _ in $(seq 60); do "$@" > /dev/null 2>&1 && return; sleep 0.5; done
  echo "не запустился: $name, см. $D/log/$name.log"; tail -5 "$D/log/$name.log"; exit 1
}
pbx() {
  PBX_BIND=0.0.0.0:15080 LIVEKIT_SIP_ADDRESS=$IP:15060 SIP_OPERATOR_ADDRESS=127.0.0.1:15090 \
    PBX_RTP_START=43000 PBX_RTP_END=43400 VOICE_OUTBOUND_NUMBER=+996555100100 sh deploy/voice/asterisk/render.sh "$D/pbx"
  local lib; lib=$(cd "$(dirname "$ASTERISK_BIN")/.." && pwd)
  mkdir -p "$D/pbx/var"
  cat > "$D/pbx/asterisk.conf" <<Y
[directories]
astetcdir => $D/pbx
astmoddir => $lib/lib/asterisk/modules
astvarlibdir => $lib/var/lib/asterisk
astdatadir => $lib/var/lib/asterisk
astdbdir => $D/pbx/var
astkeydir => $D/pbx/var
astspooldir => $D/pbx/var
astrundir => /tmp
astlogdir => $D/log
Y
  start pbx "$ASTERISK_BIN" -f -C "$D/pbx/asterisk.conf"
  wait_for pbx "$ASTERISK_BIN" -C "$D/pbx/asterisk.conf" -rx "core waitfullybooted"
}
worker() { start voice "$PY" -m voice_gateway.worker; }
api() { DATABASE_URL=$RUNTIME_DB start api "$PY" -m gunicorn config.wsgi:application --bind "127.0.0.1:${VOICE_API_PORT:-18000}" --workers 2 --threads 8 --no-control-socket; }

up() {
  [ -n "$IP" ] || { echo "нужен сетевой адрес: livekit-sip не работает на loopback, задайте VOICE_LOCAL_IP"; exit 1; }
  [ -x "$SIP_BIN" ] || { echo "нет livekit-sip: выполните scripts/build-livekit-sip.sh"; exit 1; }
  if [ ! -d "$D/pgdata" ]; then
    "$PG/initdb" -D "$D/pgdata" -U allmanager_bootstrap --encoding=UTF8 --locale=C --auth=scram-sha-256 --pwfile=<(echo "$POSTGRES_PASSWORD") > "$D/log/initdb.log"
  fi
  "$PG/pg_ctl" -D "$D/pgdata" status > /dev/null || "$PG/pg_ctl" -D "$D/pgdata" -l "$D/log/postgres.log" -o "-p $PGPORT -k /tmp -c listen_addresses=127.0.0.1" -w start > /dev/null
  if ! PGPASSWORD=$POSTGRES_PASSWORD "$PG/psql" -U allmanager_bootstrap -d allmanager -Atc 'select 1' > /dev/null 2>&1; then
    PGPASSWORD=$POSTGRES_PASSWORD "$PG/createdb" -U allmanager_bootstrap allmanager
    PATH=$PG:$PATH PGPASSWORD=$POSTGRES_PASSWORD POSTGRES_USER=allmanager_bootstrap POSTGRES_DB=allmanager sh scripts/init-runtime-role.sh > /dev/null
  fi
  mkdir -p "$D/redis" "$D/s3"
  start redis redis-server --port 16379 --bind 127.0.0.1 --dir "$D/redis" --appendonly yes
  wait_for redis redis-cli -p 16379 ping
  AWS_ACCESS_KEY_ID=$S3_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY=$S3_SECRET_ACCESS_KEY start s3 weed mini -dir="$D/s3" -ip=127.0.0.1 -ip.bind=127.0.0.1 -s3.port=18333 -master.port=19333 -volume.port=19340 -filer.port=18888 -admin.port=23647 -webdav=false -master.volumeSizeLimitMB=64
  cat > "$D/livekit.yaml" <<Y
port: 17880
bind_addresses: ["127.0.0.1"]
rtc: {tcp_port: 17881, port_range_start: 52000, port_range_end: 52400, use_external_ip: false, node_ip: 127.0.0.1}
redis: {address: "127.0.0.1:16379"}
keys: {devkey: $LIVEKIT_API_SECRET}
webhook: {api_key: devkey, urls: ["http://127.0.0.1:18090/livekit/webhook"]}
logging: {level: warn}
Y
  cat > "$D/sip.yaml" <<Y
api_key: devkey
api_secret: $LIVEKIT_API_SECRET
ws_url: ws://127.0.0.1:17880
redis: {address: "127.0.0.1:16379"}
sip_port: 15060
rtp_port: 41000-41400
health_port: 18091
listen_ip: $IP
use_external_ip: false
allow_private_destinations: true
logging: {level: info}
Y
  start livekit livekit-server --config "$D/livekit.yaml"
  wait_for livekit curl -fsS http://127.0.0.1:17880
  start sip "$SIP_BIN" --config "$D/sip.yaml"
  DATABASE_URL=$MIGRATOR_DB "$PY" manage.py migrate --noinput > "$D/log/migrate.log"
  wait_for s3 curl -sS http://127.0.0.1:18333
  DATABASE_URL=$RUNTIME_DB "$PY" manage.py init_storage
  DATABASE_URL=$BOOTSTRAP_DB "$PY" manage.py seed_voice_local --password "${VOICE_STAND_PASSWORD:-}" | tail -1 > "$D/seed.json"
  api; wait_for api curl -fsS "$VOICE_DJANGO_URL/ready/"
  DATABASE_URL=$WORKER_DB start celery "$PY" -m celery -A config worker --loglevel=INFO --concurrency=2
  DATABASE_URL=$WORKER_DB start beat "$PY" -m celery -A config beat --loglevel=INFO --schedule="$D/beat"
  wait_for sip curl -fsS http://127.0.0.1:18091
  "$PY" -m voice_gateway.provision
  [ -z "${ASTERISK_BIN:-}" ] || pbx
  worker; wait_for voice curl -fsS http://127.0.0.1:18090/ready
  status
}
status() {
  for name in redis s3 livekit sip ${ASTERISK_BIN:+pbx} api celery beat voice; do alive "$name" && echo "  работает  $name" || echo "  НЕТ       $name"; done
  curl -sS http://127.0.0.1:18090/ready || true; echo
  curl -sS "$VOICE_DJANGO_URL/ready/?optional=1" || true; echo
}
down() {
  for name in voice pbx beat celery api sip livekit s3 redis; do stop "$name"; done
  "$PG/pg_ctl" -D "$D/pgdata" -m fast stop > /dev/null 2>&1 || true
}
case "${1:-}" in
  up) up ;;
  down) down ;;
  status) status ;;
  smoke) shift; exec env VOICE_LOCAL_DIR="$D" DATABASE_URL="$BOOTSTRAP_DB" "$PY" -m deploy.voice.smoke "$@" ;;
  stop-one) stop "$2" ;;
  start-one) case "$2" in voice) worker ;; api) api ;; *) echo "voice или api"; exit 2 ;; esac ;;
  crash-one) kill -9 "$(cat "$D/pid/$2")"; rm -f "$D/pid/$2" ;;
  reset) down; echo "Состояние стенда: $D. Удалите каталог вручную, если оно больше не нужно." ;;
  *) echo "Использование: $0 up|down|status|smoke|reset"; exit 2 ;;
esac
