from django.core.management.base import BaseCommand, CommandError

from core import storage


class Command(BaseCommand):
    """Creates the private bucket for call audio when it is missing. Safe to repeat."""

    help = "Create the private S3 bucket for recordings if it does not exist."

    def handle(self, *args, **options):
        try:
            created = storage.ensure_bucket()
        except storage.StorageUnavailable as exc:
            raise CommandError(f"Хранилище недоступно: {exc.code}")
        self.stdout.write("bucket created" if created else "bucket exists")
