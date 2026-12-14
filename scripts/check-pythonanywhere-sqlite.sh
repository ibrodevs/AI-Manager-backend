#!/usr/bin/env bash
# Synthetic acceptance; never uses an existing database or inherits credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
repo=$(pwd)
python_bin=$(command -v "${PYTHON_BIN:-python3}")
tmp=$(mktemp -d /tmp/aimanager-sqlite-acceptance.XXXXXXXX)
trap 'rm -rf -- "$tmp"' EXIT
run() {
  env -i PATH="/usr/bin:/bin" HOME="$tmp" LANG=C.UTF-8 PYTHONDONTWRITEBYTECODE=1 \
    PYTHONANYWHERE_FREE=1 DJANGO_DEBUG=0 DJANGO_SECRET_KEY=synthetic-acceptance-only-not-a-deployment-secret \
    DATABASE_URL="sqlite:///$tmp/db.sqlite3" DJANGO_ALLOWED_HOSTS=testserver \
    ALLOW_OUTBOUND_EMAIL=0 IDENTITY_EMAIL_ENABLED=0 COMMUNICATIONS_OUTBOUND_ENABLED=0 \
    AUDIO_STORAGE_ENABLED=0 GATEWAY6_SYNTHETIC_ENABLED=1 DEMONSTRATION_ENABLED=1 \
    DEMONSTRATION_SYNTHETIC_ONLY=1 \
    "$python_bin" "$repo/manage.py" "$@"
}

run check
run makemigrations --check --dry-run
run migrate --noinput
run shell -c '
from django.conf import settings
from django.db import connection
from django.test import Client
assert connection.vendor == "sqlite"
for name in ("ALLOW_OUTBOUND_EMAIL", "IDENTITY_EMAIL_ENABLED", "COMMUNICATIONS_OUTBOUND_ENABLED", "AUDIO_STORAGE_ENABLED", "ANTHROPIC_API_KEY", "GOOGLE_CLIENT_ID", "GOOGLE_CLIENT_SECRET", "VOICE_SERVICE_KEYS"):
    assert not getattr(settings, name), name
result = Client().get("/ready/")
assert result.status_code == 200, result.content
assert result.json().get("providersConfigured") is False
print("SQLite readiness: 200, providers not configured")
'
run test core.test_stage2_isolation core.platform5.test_plans core.test_stage7_journeys core.gateway6 core.communications.test_channels core.test_communications_delivery core.test_google_oauth core.test_deployment --noinput
