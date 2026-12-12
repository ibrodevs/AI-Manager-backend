"""Prepare synthetic HTTP tests on a disposable local PostgreSQL only.

The fixed password is public by design and must never be installed remotely.
Production/staging roles are provisioned separately with private credentials.
"""
import os
from urllib.parse import urlsplit
import psycopg

url=os.environ["DATABASE_URL"]
if urlsplit(url).hostname not in {"localhost","127.0.0.1","::1"}:
    raise SystemExit("CI setup only accepts a disposable local PostgreSQL.")
with psycopg.connect(url) as conn:
    role=conn.execute("SELECT rolsuper,rolcreaterole,rolcreatedb,rolbypassrls FROM pg_roles WHERE rolname='allmanager_runtime'").fetchone()
    if not role:
        conn.execute("CREATE ROLE allmanager_runtime LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD 'ci-runtime-only'")
    elif any(role):
        raise SystemExit("Existing CI runtime is privileged; refusing to alter it.")
    conn.execute("GRANT USAGE ON SCHEMA public TO allmanager_runtime")
    conn.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO allmanager_runtime")
    conn.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO allmanager_runtime")

    worker=conn.execute("SELECT rolsuper,rolcreaterole,rolcreatedb,rolbypassrls FROM pg_roles WHERE rolname='allmanager_worker'").fetchone()
    if not worker:
        conn.execute("CREATE ROLE allmanager_worker LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS PASSWORD 'ci-worker-only'")
    elif any(worker):
        raise SystemExit("Existing CI worker is privileged; refusing to alter it.")
    conn.execute("GRANT USAGE ON SCHEMA public TO allmanager_worker")
    conn.execute("GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO allmanager_worker")
    conn.execute("GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO allmanager_worker")
