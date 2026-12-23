"""Local walkthrough of the path from a new company to admission (docs/MODERATION.md)."""

import os
from types import SimpleNamespace

import pyotp
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from core import models as m, services as s
from core.auth import cipher
from core.middleware import set_tenant

HOURS = {day: [["09:00", "18:00"]] for day in ["mon", "tue", "wed", "thu", "fri"]}
VALUES = {
    "company.name": "Пилот",
    "company.sphere": "autoservice",
    "branch.hours": HOURS,
    "branch.phones": "+996555000010",
    "style.greeting": "Здравствуйте! Это Пилот, я виртуальный помощник. Чем помочь?",
    "style.languages": ["ru", "ky"],
    "stop.topics": "Политика",
}


class Command(BaseCommand):
    help = "LOCAL ONLY. Pilot company at a chosen stage and, optionally, a moderator account."

    def add_arguments(self, p):
        p.add_argument("--email", default="pilot.owner@example.com")
        p.add_argument("--name", default="Пилот")
        p.add_argument("--stage", choices=["empty", "published", "queued"], default="empty")
        p.add_argument("--moderator", help="Also create a platform account with this email.")

    @transaction.atomic
    def handle(self, *args, **o):
        if not settings.DEBUG:
            raise CommandError("The pilot walkthrough is disabled outside DEBUG.")
        if not os.getenv("PROVISION_PASSWORD"):
            raise CommandError("Set PROVISION_PASSWORD for the local accounts.")
        call_command("provision_company", email=o["email"], name=o["name"], sphere="autoservice", stdout=self.stdout)
        member = m.Membership.objects.select_related("company", "user").get(user__username=o["email"].lower())
        set_tenant(member.company_id)
        ctx = SimpleNamespace(company=member.company, member=member, user=member.user, META={})
        if o["stage"] != "empty":
            self.fill(ctx)
            s.publish(ctx)
        if o["stage"] == "queued":
            s.submit_moderation(ctx)
        if o["moderator"]:
            self.moderator(o["moderator"].lower())

    def fill(self, ctx):
        draft = s.draft(ctx.company)
        for f in (f for b in s.BLOCKS for f in b["fields"]):
            draft.fields[f["key"]] = VALUES.get(f["key"]) or (f["options"][0] if f["kind"] == "select" else "Пример для пилота")
        draft.save()
        for n in range(1, 6):
            m.Service.objects.create(company=ctx.company, name=f"Услуга {n}", price_type="exact", price_min=100000)
        for n in range(1, 11):
            m.Faq.objects.create(company=ctx.company, question=f"Вопрос {n}", short_answer="Ответ для пилота")

    def moderator(self, email):
        users = get_user_model().objects
        if users.filter(username=email).exists():
            self.stdout.write(f"Moderator {email} already exists, not changed.")
            return
        user = users.create_superuser(username=email, email=email, password=os.environ["PROVISION_PASSWORD"])
        secret = os.getenv("PROVISION_MODERATOR_TOTP") or pyotp.random_base32()
        m.MFADevice.objects.create(user=user, confirmed=True, encrypted_secret=cipher().encrypt(secret.encode()).decode())
        self.stdout.write(f"Moderator: {email}\nTOTP secret (local only): {secret}\nConsole: /admin/core/moderation/")
