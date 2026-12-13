#!/usr/bin/env python3
"""Protect a synthetic Compose database and rehearse restore in a *new* database.

Matched PostgreSQL server image provides pg_dump/pg_restore. No DSN in argv.
Nothing connects to a hosted system. Keep the filesystem target encrypted.
"""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import tempfile
from uuid import uuid4

ROOT = Path(__file__).resolve().parent
SOURCE_DB = "allmanager_stage7"
OWNER = "allmanager_bootstrap"
TARGET_DB_PREFIX = "allmanager_stage7_restore_"
STAGE7_IDENTITY = "allmanager-stage7"
# Private *synthetic* cohorts: a same-count restore with changed booking, demo or
# attachment bytes must fail. Aggregate only fixed-length digests, never file
# payloads; keep compact evidence below the monitor's 4096-byte receipt limit.
COHORTS = ("core_clinicticket", "core_appointment", "core_demosession", "core_demotransfer",
           "core_demotemplate", "core_supportfile", "core_inboxfile", "core_crmleadfile",
           "core_companylogo", "core_callrecording", "core_widgetinstallation", "core_gatewaysession")
ROW_DIGESTS = " UNION ALL ".join(
    f"SELECT '{name}' AS rel, encode(sha256(convert_to(row_to_json(r)::text,'UTF8')),'hex') AS h "
    f"FROM public.{name} AS r" for name in COHORTS
)
WITNESS = f"""
SELECT json_build_object(
 'migrations', (SELECT count(*) FROM django_migrations),
 'forcedRls', (SELECT count(*) FROM pg_class WHERE relnamespace='public'::regnamespace AND relrowsecurity AND relforcerowsecurity),
 'users', (SELECT count(*) FROM auth_user),
 'companies', (SELECT count(*) FROM core_company),
 'clinicTickets', (SELECT count(*) FROM core_clinicticket),
 'supportAttachments', (SELECT count(*) FROM core_supportfile),
 'gatewayEvents', (SELECT count(*) FROM core_gatewayevent),
 'protectedCohortsSha256', (
    SELECT encode(sha256(convert_to(coalesce(string_agg(rel || ':' || h, ';'
        ORDER BY rel COLLATE "C", h COLLATE "C"), ''), 'UTF8')), 'hex')
    FROM ({ROW_DIGESTS}) AS protected),
 'gatewaySessionFingerprint', (SELECT md5(coalesce(string_agg(row_to_json(s)::text,'' ORDER BY id),'')) FROM core_gatewaysession s))
"""


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-env", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--confirm-isolated-synthetic", action="store_true", required=True)
    args = parser.parse_args()
    env_file = args.private_env.resolve(strict=True)
    if not env_file.is_file() or env_file.is_relative_to(ROOT.parent.parent) or env_file.stat().st_mode & 0o077:
        raise SystemExit("Use a private environment file outside the checkout (0600 or stricter).")
    output = args.output.resolve(strict=True)
    if not output.is_dir() or output.stat().st_mode & 0o077 or ROOT.parent.parent in output.parents or output == ROOT.parent.parent:
        raise SystemExit("Choose a private output directory (0700) outside the repository.")
    # Forbid inheriting a remote Docker context/host or Compose override from the caller.
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PG", "COMPOSE_", "DOCKER_"))}
    docker = ["docker", "--context", "default", "compose", "--project-name", STAGE7_IDENTITY,
              "--env-file", str(env_file), "-f", str(ROOT / "compose.yaml")]
    prefix = docker + ["exec", "-T", "db"]
    psql = ["psql", "-XAtq", "-v", "ON_ERROR_STOP=1", "-U", OWNER]
    os.umask(0o077)
    uid = uuid4().hex[:20]
    target = TARGET_DB_PREFIX + uid
    started = datetime.now(timezone.utc)
    stamp = started.strftime("%Y%m%dT%H%M%SZ")
    archive = output / f"stage7-synthetic-{stamp}-{uid}.dump"
    receipt = archive.with_suffix(".json")
    made_target = False

    def command(args, **kwargs):
        return subprocess.run(prefix + args, check=True, env=env, stderr=subprocess.PIPE, **kwargs)

    def query(db, sql):
        return command(psql + ["-d", db, "-c", sql], stdout=subprocess.PIPE).stdout.decode().strip()

    try:
        # Changes between snapshots are conservatively reported, never passed.
        before = query(SOURCE_DB, WITNESS)
        with tempfile.TemporaryDirectory(prefix=".stage7-backup-", dir=output) as scratch:
            temp = Path(scratch) / "backup.dump"
            with temp.open("xb") as stream:
                command(["pg_dump", "--format=custom", "-U", OWNER, "-d", SOURCE_DB], stdout=stream)
            with temp.open("rb") as stream:
                sha = hashlib.file_digest(stream, "sha256").hexdigest()
            # A valid backup remains protected on disk even if the rehearsal fails.
            temp.rename(archive)
        query("postgres", f"CREATE DATABASE {target} TEMPLATE template0")
        made_target = True
        with archive.open("rb") as stream:
            command(["pg_restore", "--exit-on-error", "--single-transaction", "-U", OWNER, "-d", target], stdin=stream,
                    stdout=subprocess.DEVNULL)
        after = query(SOURCE_DB, WITNESS)
        restored = query(target, WITNESS)
        if not (json.loads(before) == json.loads(after) == json.loads(restored)):
            raise RuntimeError("Synthetic source changed or restore evidence disagrees.")
        elapsed = round((datetime.now(timezone.utc)-started).total_seconds(), 2)
        report = {"checkedAt": started.isoformat(), "archive": archive.name, "sha256": sha,
                  "verifiedRestore": True, "elapsedSeconds": elapsed,
                  "serverVersion": query(SOURCE_DB, "SHOW server_version"),
                  "witness": json.loads(restored)}
        with receipt.open("x") as stream:
            json.dump(report, stream, ensure_ascii=False, sort_keys=True)
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    except (OSError, subprocess.SubprocessError, RuntimeError, ValueError):
        raise SystemExit("Stage 7 synthetic backup or restore failed. No verified receipt was generated. Inspect locally.") from None
    finally:
        if made_target:
            try:
                query("postgres", f"DROP DATABASE {target}")
            except (OSError, subprocess.SubprocessError):
                print("Only the named disposable restore database remains; contact the staging operator.")


if __name__ == "__main__":
    main()
