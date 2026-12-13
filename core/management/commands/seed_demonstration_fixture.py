"""Only explicit independent synthetic PostgreSQL; never edits existing identities."""
import base64
import binascii
import os
from uuid import NAMESPACE_DNS, uuid5

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone

from core import models as m
from core.auth import cipher
from core.identity_models import AccountProfile, VerifiedContact
from core.middleware import set_tenant

ADDRESSES = {"ADMIN": "s7.demo.admin@example.invalid", "OWNER": "s7.demo.owner@example.invalid"}
COMPANY = uuid5(NAMESPACE_DNS, "s7.demo.questionnaire.company.example.invalid")


class Command(BaseCommand):
    help = "Create two isolated Stage 7 E2E accounts with private MFA and a blank synthetic questionnaire."

    @transaction.atomic
    def handle(self, *args, **options):
        if (connection.vendor != "postgresql" or os.getenv("STAGE7_DEMO_FIXTURE_ONLY") != "1"
                or not settings.DEMONSTRATION_ENABLED or not settings.DEMONSTRATION_SYNTHETIC_ONLY
                or settings.COMMUNICATIONS_OUTBOUND_ENABLED or settings.ALLOW_OUTBOUND_EMAIL):
            raise CommandError("Requires dedicated synthetic PostgreSQL, demo synthetic-only, and no outbound.")
        users = get_user_model().objects
        if (users.exclude(username__endswith="@example.invalid").exclude(username="demo.owner@example.com").exists()
                or users.filter(username__in=ADDRESSES.values()).exists()):
            raise CommandError("Existing or non-fixture identities detected. Use an independent synthetic database.")
        credentials = {}
        for key in ADDRESSES:
            prefix = "E2E_S7_DEMO_" + key + "_"
            password, seed = os.getenv(prefix + "PASSWORD", ""), os.getenv(prefix + "TOTP", "")
            try:
                if len(password) < 20 or len(base64.b32decode(seed.upper())) != 20:
                    raise ValueError
                validate_password(password)
            except (ValueError, TypeError, binascii.Error):
                raise CommandError("Provide fresh private test passwords and 20-byte TOTP seeds via env.") from None
            credentials[key] = (password, seed.upper())
        if len({x for pair in credentials.values() for x in pair}) != 4:
            raise CommandError("Each fixture password and TOTP seed must be distinct.")
        result = {}
        for key, address in ADDRESSES.items():
            password, seed = credentials[key]
            user = users.create_user(username=address, email=address, password=password,
                                     is_staff=key == "ADMIN", is_superuser=key == "ADMIN")
            VerifiedContact.objects.create(user=user, channel="email", value=address)
            AccountProfile.objects.create(user=user, terms_version="stage2-v1", terms_accepted_at=timezone.now())
            m.MFADevice.objects.create(user=user, encrypted_secret=cipher().encrypt(seed.encode()).decode(), confirmed=True)
            result[key] = user
        set_tenant(COMPANY)
        c = m.Company.objects.create(pk=COMPANY, name="Stage 7 Demonstration Lab", sphere="other", status="onboarding")
        c.organization = m.Organization.objects.create(company=c, name=c.name)
        c.save(update_fields=["organization"])
        m.Membership.objects.create(company=c, user=result["OWNER"], role="owner")
        m.Questionnaire.objects.create(company=c, version=1, status="draft", fields={"company.name": c.name})
        self.stdout.write("Isolated Stage 7 admin and owner provisioned; draft description remains empty.")
