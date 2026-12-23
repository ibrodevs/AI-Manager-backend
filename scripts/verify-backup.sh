#!/bin/sh
# Restores a dump into a separate temporary database, compares it with the source and removes it.
#   DATABASE_BOOTSTRAP_URL=... scripts/verify-backup.sh backups/allmanager-....dump
# The working database is only read. Tables that received rows after the dump are reported, not failed.
set -eu
: "${DATABASE_BOOTSTRAP_URL:?Set DATABASE_BOOTSTRAP_URL}"
DUMP=${1:?путь к файлу .dump}
NAME="restore_check_$$"
BASE=${DATABASE_BOOTSTRAP_URL%/*}
TARGET="$BASE/$NAME"
psql "$DATABASE_BOOTSTRAP_URL" -qc "CREATE DATABASE $NAME"
trap 'psql "$DATABASE_BOOTSTRAP_URL" -qc "DROP DATABASE IF EXISTS $NAME"' EXIT
pg_restore --dbname="$TARGET" --exit-on-error "$DUMP"
q() { psql "$1" -Atc "$2"; }
TABLES="SELECT tablename FROM pg_tables WHERE schemaname='public' ORDER BY 1"
# Names and commands only: PostgreSQL prints the same condition differently after a restore.
POLICIES="SELECT tablename, policyname, cmd, qual IS NULL, with_check IS NULL FROM pg_policies ORDER BY 1, 2"
FORCED="SELECT relname FROM pg_class WHERE relforcerowsecurity ORDER BY 1"
for check in "$TABLES" "$POLICIES" "$FORCED"; do
  [ "$(q "$DATABASE_BOOTSTRAP_URL" "$check")" = "$(q "$TARGET" "$check")" ] || { echo "FAIL: схема или политики RLS отличаются" >&2; exit 1; }
done
rows=0
for table in $(q "$TARGET" "$TABLES"); do
  restored=$(q "$TARGET" "SELECT count(*) FROM \"$table\""); source=$(q "$DATABASE_BOOTSTRAP_URL" "SELECT count(*) FROM \"$table\"")
  rows=$((rows + restored))
  [ "$restored" = "$source" ] || echo "после копии изменилась $table: в копии $restored, сейчас $source"
done
[ "$rows" -gt 0 ] || { echo "FAIL: копия пуста" >&2; exit 1; }
# The runtime role must see nothing without a tenant, exactly as in the working database.
hidden=$(psql "$TARGET" -Atqc "SET ROLE allmanager_runtime; SELECT count(*) FROM core_lead")
[ "$hidden" = 0 ] || { echo "FAIL: RLS в копии не действует" >&2; exit 1; }
echo "OK: восстановлено таблиц $(q "$TARGET" "$TABLES" | wc -l | tr -d ' '), строк $rows, политик $(q "$TARGET" "SELECT count(*) FROM pg_policies"); RLS действует"
[ -z "${KEEP_RESTORED:-}" ] || { trap - EXIT; echo "$TARGET" | sed 's#://.*@#://…@#'; }
