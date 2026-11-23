"""PythonAnywhere always-on runner; uses existing task bodies without a broker."""
import logging
import time

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections, connection
from core.tasks import deliver_outbox, expire_offers

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Process outbox and waitlist every 5 seconds without Redis/Celery beat."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true")
        parser.add_argument("--interval", type=int, default=5)

    def handle(self, *args, **options):
        if options["interval"] < 1:
            raise CommandError("Interval must be at least 1 second.")
        # Main settings read DATABASE_URL before connecting. A separate worker
        # credential must be selected via DATABASE_URL before Django starts.
        free_sqlite = settings.PYTHONANYWHERE_FREE and connection.vendor == "sqlite"
        if free_sqlite and not options["once"]:
            raise CommandError("Free hosting supports manual --once runs only; no always-on worker.")
        if not settings.DEBUG and not free_sqlite:
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")
                role, superuser, bypass = cursor.fetchone()
            if role != "allmanager_worker" or superuser or bypass:
                raise CommandError("Background jobs require allmanager_worker without SUPERUSER/BYPASSRLS.")
        try:
            while True:
                for task in (expire_offers, deliver_outbox):
                    close_old_connections()
                    try:
                        task.run()
                    except Exception:
                        if options["once"]:
                            raise
                        logger.exception("Background task failed: %s", task.name)
                close_old_connections()
                if options["once"]:
                    return
                time.sleep(options["interval"])
        except KeyboardInterrupt:
            self.stdout.write("Background runner stopped.")
