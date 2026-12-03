#!/usr/bin/env python3
"""Run with the site's virtualenv: python scripts/setup_demo.py --email EMAIL."""

import argparse
import os
from pathlib import Path
import sqlite3
import sys
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")


def main():
    parser = argparse.ArgumentParser(description="Back up SQLite, migrate and provision an editable demo owner.")
    parser.add_argument("--email", default="demo.owner@example.com")
    parser.add_argument("--password-only", action="store_true", help="Enable password-only demo login.")
    args = parser.parse_args()
    import django
    django.setup()
    from django.conf import settings
    from django.core.management import call_command

    database = settings.DATABASES["default"]
    if database["ENGINE"].endswith("sqlite3"):
        path = Path(database["NAME"])
        if path.exists() and path.stat().st_size:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            backup = path.with_name(f"{path.name}.demo-backup-{stamp}")
            # Private destination; sqlite backup also includes committed WAL rows.
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            with sqlite3.connect(path) as source, sqlite3.connect(backup) as target:
                source.backup(target)
            print(f"SQLite backup: {backup}")
    call_command("migrate", interactive=False)
    call_command("provision_demo", email=args.email, password_only=args.password_only)


if __name__ == "__main__":
    main()
