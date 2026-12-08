"""Run from the project's virtualenv before updating the free web app."""

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

project = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(project))
load_dotenv(project / ".env", override=False)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")


def main():
    import django
    django.setup()
    from django.conf import settings
    from django.db import connection
    from core.deploy_backup import snapshot_sqlite

    if not settings.PYTHONANYWHERE_FREE or connection.vendor != "sqlite" or settings.DEBUG:
        raise SystemExit("This command is for the production free SQLite profile only.")
    database = Path(settings.DATABASES["default"]["NAME"])
    backup = snapshot_sqlite(database, project / "backups")
    print(f"Verified SQLite snapshot: {backup.name}")


if __name__ == "__main__":
    main()
