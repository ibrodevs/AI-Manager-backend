#!/bin/sh
set -eu

# Used by the official Postgres image on first initialization only.
psql -v ON_ERROR_STOP=1 \
  --username "$POSTGRES_USER" \
  --dbname "$POSTGRES_DB" \
  --set=staging_db="$POSTGRES_DB" \
  --set=migrator_password="$DATABASE_MIGRATOR_PASSWORD" \
  --set=runtime_password="$DATABASE_RUNTIME_PASSWORD" \
  --set=worker_password="$DATABASE_WORKER_PASSWORD" <<'SQL'
CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE ROLE allmanager_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD :'migrator_password';
CREATE ROLE allmanager_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD :'runtime_password';
CREATE ROLE allmanager_worker LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD :'worker_password';

GRANT allmanager_runtime TO allmanager_worker;
REVOKE CONNECT ON DATABASE :"staging_db" FROM PUBLIC;
GRANT CONNECT ON DATABASE :"staging_db" TO allmanager_migrator, allmanager_runtime, allmanager_worker;
GRANT USAGE, CREATE ON SCHEMA public TO allmanager_migrator;
GRANT USAGE ON SCHEMA public TO allmanager_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE allmanager_migrator IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO allmanager_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE allmanager_migrator IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO allmanager_runtime;
SQL
