from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from core.demonstration.models import DemoQuota, DemoSession
from core.platform5.access import _setting


def cleanup_expired_demonstrations():
    # No credentials, origin or contents in output; same predicate under SQL and in ORM.
    now = timezone.now()
    with _setting("app.demo_gc", "true"):
        expired, _ = DemoSession.objects.filter(expires_at__lte=now).delete()
    quotas, _ = DemoQuota.objects.filter(window__lt=now - timedelta(days=2)).delete()
    return expired, quotas


class Command(BaseCommand):
    help = "Purge expired synthetic demonstration records and old aggregate quotas without external calls."

    def handle(self, *args, **options):
        expired, quotas = cleanup_expired_demonstrations()
        self.stdout.write(f"expired_demonstrations={expired} old_quotas={quotas}")
