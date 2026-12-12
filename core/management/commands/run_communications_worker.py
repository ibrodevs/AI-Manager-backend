"""Run continuously on a restricted PostgreSQL worker role; no broker required."""
import logging
import time

from django.core.management.base import BaseCommand, CommandError
from django.db import close_old_connections, connection

from core.communications.delivery_worker import tick
from core.isolation import runtime_database_issues


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Run durable communications and clinic expiry. Requires restricted PostgreSQL."

    def add_arguments(self, parser):
        parser.add_argument("--once",action="store_true")
        parser.add_argument("--interval",type=float,default=2)
        parser.add_argument("--budget",type=int,default=50)

    def handle(self,*args,**options):
        if not 0.5 <= options["interval"] <= 15 or not 1 <= options["budget"] <= 100:
            raise CommandError("Interval must be 0.5–15s, budget 1–100 jobs/company.")
        problems = runtime_database_issues(connection)
        if problems:
            raise CommandError("Unsafe communications database role: " + ", ".join(problems))
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_user")
            if cursor.fetchone()[0] != "allmanager_worker":
                raise CommandError("Use the separate allmanager_worker database credential.")
        try:
            while True:
                close_old_connections()
                try:
                    result = tick(budget=options["budget"])
                except Exception:
                    if options["once"]:
                        raise CommandError("Communications tick failed.") from None
                    # A dropped connection should not terminate the process or
                    # expose credentials. An old heartbeat makes this visible.
                    logger.warning("Communications tick failed; retrying")
                    time.sleep(options["interval"])
                    continue
                if options["once"]:
                    if result["failed"]:
                        raise CommandError("At least one company could not be processed.")
                    self.stdout.write(f"Processed {result['processed']} pending communication jobs.")
                    return
                time.sleep(options["interval"])
        except KeyboardInterrupt:
            self.stdout.write("Communications worker stopped.")
