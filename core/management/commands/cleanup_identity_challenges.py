from django.core.management.base import BaseCommand
from django.utils import timezone

from core.identity_models import IdentityChallenge, IdentityRate


class Command(BaseCommand):
    help = "Remove expired identity challenges and rate buckets. Does not remove users or sessions."

    def handle(self, *args, **kwargs):
        now = timezone.now()
        challenges, _ = IdentityChallenge.objects.filter(expires_at__lte=now).delete()
        buckets, _ = IdentityRate.objects.filter(expires_at__lte=now).delete()
        self.stdout.write(f"Expired challenges: {challenges}; expired rate buckets: {buckets}")
