#!/bin/sh
# Verifies the separation of database roles and FORCE RLS on every tenant table.
set -eu
: "${DATABASE_BOOTSTRAP_URL:?Set DATABASE_BOOTSTRAP_URL}"
bad=$(psql "$DATABASE_BOOTSTRAP_URL" -Atc "SELECT string_agg(rolname, ' ') FROM pg_roles WHERE rolname IN ('allmanager_migrator','allmanager_runtime','allmanager_worker') AND (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb)")
[ -z "$bad" ] || { echo "FAIL: лишние права у ролей: $bad"; exit 1; }
open=$(psql "$DATABASE_BOOTSTRAP_URL" -Atc "SELECT string_agg(c.relname, ' ') FROM pg_class c JOIN pg_attribute a ON a.attrelid = c.oid AND a.attname = 'company_id' WHERE c.relkind = 'r' AND c.relnamespace = 'public'::regnamespace AND NOT (c.relrowsecurity AND c.relforcerowsecurity)")
[ -z "$open" ] || { echo "FAIL: нет FORCE RLS: $open"; exit 1; }
owner=$(psql "$DATABASE_BOOTSTRAP_URL" -Atc "SELECT string_agg(DISTINCT tableowner, ' ') FROM pg_tables WHERE schemaname = 'public'")
[ "$owner" = allmanager_migrator ] || { echo "FAIL: владелец таблиц: $owner"; exit 1; }
echo "OK: роли без SUPERUSER и BYPASSRLS, FORCE RLS на всех таблицах с company_id, владелец — мигратор"
