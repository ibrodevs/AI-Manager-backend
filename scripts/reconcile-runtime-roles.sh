#!/bin/sh
set -eu

# Run once for an existing Compose volume that was created before the
# bootstrap/migrator roles were separated. DATABASE_BOOTSTRAP_URL must point
# to a PostgreSQL role that may create and alter roles.
: "${DATABASE_BOOTSTRAP_URL:?Set DATABASE_BOOTSTRAP_URL}"
: "${DATABASE_MIGRATOR_PASSWORD:?Set DATABASE_MIGRATOR_PASSWORD}"
: "${DATABASE_RUNTIME_PASSWORD:?Set DATABASE_RUNTIME_PASSWORD}"
: "${DATABASE_WORKER_PASSWORD:?Set DATABASE_WORKER_PASSWORD}"

psql "$DATABASE_BOOTSTRAP_URL" \
  -v ON_ERROR_STOP=1 \
  --set=migrator_password="$DATABASE_MIGRATOR_PASSWORD" \
  --set=runtime_password="$DATABASE_RUNTIME_PASSWORD" \
  --set=worker_password="$DATABASE_WORKER_PASSWORD" <<'SQL'
CREATE EXTENSION IF NOT EXISTS btree_gist;

SELECT format(
  'CREATE ROLE allmanager_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD %L',
  :'migrator_password'
) WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'allmanager_migrator') \gexec
SELECT format(
  'CREATE ROLE allmanager_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD %L',
  :'runtime_password'
) WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'allmanager_runtime') \gexec
SELECT format(
  'CREATE ROLE allmanager_worker LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD %L',
  :'worker_password'
) WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'allmanager_worker') \gexec

ALTER ROLE allmanager_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD :'runtime_password';
ALTER ROLE allmanager_worker LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD :'worker_password';

GRANT allmanager_runtime TO allmanager_worker;
GRANT CONNECT ON DATABASE allmanager TO allmanager_migrator, allmanager_runtime, allmanager_worker;
GRANT USAGE, CREATE ON SCHEMA public TO allmanager_migrator;
GRANT USAGE ON SCHEMA public TO allmanager_runtime;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO allmanager_runtime;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO allmanager_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE allmanager_migrator IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO allmanager_runtime;
ALTER DEFAULT PRIVILEGES FOR ROLE allmanager_migrator IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO allmanager_runtime;

-- Keep this last: on legacy volumes the connection may itself use the old
-- superuser migrator role. All privileged reconciliation must finish first.
ALTER ROLE allmanager_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD :'migrator_password';
SQL
