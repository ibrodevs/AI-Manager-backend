#!/bin/sh
# Full PostgreSQL dump: scripts/backup-postgres.sh [directory]
# DATABASE_BOOTSTRAP_URL must be the bootstrap (superuser) role: FORCE ROW LEVEL SECURITY applies to the
# migrator and runtime roles too, and their dump would silently miss tenant rows.
set -eu
: "${DATABASE_BOOTSTRAP_URL:?Set DATABASE_BOOTSTRAP_URL}"
OUT=${1:-backups}
umask 077
mkdir -p "$OUT"
FILE="$OUT/allmanager-$(date -u +%Y%m%dT%H%M%SZ).dump"
[ "$(psql "$DATABASE_BOOTSTRAP_URL" -Atc "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user")" = t ] \
  || { echo "Роль не видит все строки (RLS): используйте bootstrap-роль." >&2; exit 1; }
pg_dump "$DATABASE_BOOTSTRAP_URL" --format=custom --file="$FILE.part"
pg_restore --list "$FILE.part" > /dev/null
mv "$FILE.part" "$FILE"
echo "$FILE"
