from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from core import models as m


class Command(BaseCommand):
    """Register or revoke a voice-gateway key id. Secrets stay in VOICE_SERVICE_KEYS_JSON (TEL 10)."""

    help = "Register (--add) or revoke (--revoke) a voice service key id."

    def add_arguments(self, parser):
        group = parser.add_mutually_exclusive_group(required=True)
        group.add_argument("--add", metavar="KEY_ID")
        group.add_argument("--revoke", metavar="KEY_ID")

    def handle(self, *args, **options):
        from django.conf import settings

        if options["add"]:
            key_id = options["add"]
            if key_id not in settings.VOICE_SERVICE_KEYS:
                raise CommandError("Секрет для key id не задан в VOICE_SERVICE_KEYS_JSON.")
            m.ServiceCredential.objects.update_or_create(key_id=key_id, defaults={"revoked_at": None})
            self.stdout.write(f"active: {key_id}")
            return
        updated = m.ServiceCredential.objects.filter(key_id=options["revoke"], revoked_at=None).update(revoked_at=timezone.now())
        self.stdout.write(f"revoked: {options['revoke']} ({updated})")
