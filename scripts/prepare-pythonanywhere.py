"""Prepare the free PythonAnywhere profile: SQLite and WSGI static files."""
import os
import subprocess
import sys
from pathlib import Path

from dotenv import load_dotenv

project = Path(__file__).resolve().parent.parent
load_dotenv(project / ".env", override=False)
sys.path.insert(0, str(project))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")


def main():
    import django
    django.setup()
    from django.conf import settings
    from django.db import connection

    if not settings.PYTHONANYWHERE_FREE or connection.vendor != "sqlite":
        raise SystemExit("Set PYTHONANYWHERE_FREE=1 and a local SQLite DATABASE_URL in .env.")
    if settings.DEBUG:
        raise SystemExit("Set DJANGO_DEBUG=0 for the hosted web app.")
    if settings.SECRET_KEY == "replace-with-a-long-random-secret":
        raise SystemExit("Replace DJANGO_SECRET_KEY with a generated secret before setup.")
    for command in (("migrate", "--noinput"), ("collectstatic", "--noinput"), ("check", "--deploy")):
        subprocess.run([sys.executable, str(project / "manage.py"), *command], check=True)
    database = Path(settings.DATABASES["default"]["NAME"])
    if database.exists():
        database.chmod(0o600)
    print("Free profile prepared: SQLite and static files. Configure WSGI and reload the Web app.")


if __name__ == "__main__":
    main()
