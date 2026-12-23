"""Two isolated companies for local voice checks. Prints JSON with short-lived tokens for the smoke test."""

import json
from datetime import timedelta

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from core import models as m
from core.auth import issue_session
from core.middleware import set_tenant

COMPANIES = [
    dict(key="a", name="Стенд: автосервис", e164="+996555100100", staff="+996700111222", service=("Замена масла", 150000),
         greeting="Здравствуйте! Автосервис, я виртуальный помощник. Разговор записывается."),
    dict(key="b", name="Стенд: клиника", e164="+996555100200", staff="", service=("Приём педиатра", 200000),
         greeting="Здравствуйте! Клиника, я виртуальный помощник. Разговор записывается."),
]
HOURS = {day: [["09:00", "19:00"]] for day in ["mon", "tue", "wed", "thu", "fri", "sat"]}


class Command(BaseCommand):
    help = "Create two labelled companies for the LOCAL voice stand. Disabled unless DJANGO_DEBUG=1."

    def add_arguments(self, parser):
        parser.add_argument("--trunk", default="local-trunk")
        parser.add_argument("--key-id", default="gateway-1")
        parser.add_argument("--lines", type=int, default=5)
        parser.add_argument("--password", default="", help="password for the browser login of the stand owners")

    def handle(self, *args, **options):
        if not settings.DEBUG:
            raise CommandError("Voice stand seed is disabled outside DEBUG.")
        m.ServiceCredential.objects.update_or_create(key_id=options["key_id"], defaults={"revoked_at": None})
        out = {spec["key"]: self._company(spec, options) for spec in COMPANIES}
        self.stdout.write(json.dumps(out))

    @transaction.atomic
    def _company(self, spec, options):
        number = m.PhoneNumber.objects.filter(e164=spec["e164"]).select_related("company").first()
        company = number.company if number else m.Company.objects.create(
            name=spec["name"], sphere="other", status="active", ai_mode="leads_only")
        set_tenant(company.pk)
        m.Company.objects.filter(pk=company.pk).update(status="active", ai_mode="leads_only")
        if not number:
            m.Moderation.objects.create(company=company, status="approved", reason="local voice stand")
            m.Subscription.objects.create(company=company, period_end=timezone.now() + timedelta(days=30), paid=True,
                                          lines_total=options["lines"], minutes_total=1000)
            branch = m.Branch.objects.create(company=company, name="Центр", address="Бишкек, Чуй 1", hours=HOURS)
            title, price = spec["service"]
            service = m.Service.objects.create(company=company, name=title, price_type="exact", price_min=price, duration_min=30)
            if spec["staff"]:
                m.Staff.objects.create(company=company, name="Администратор", transfer_phone=spec["staff"], branch=branch)
            m.Questionnaire.objects.create(
                company=company, version=1, status="published", completeness=100, published_at=timezone.now(),
                fields={"company.name": spec["name"], "style.greeting": spec["greeting"], "style.languages": ["ru", "ky"]},
                snapshot={
                    "fields": {"company.name": spec["name"], "style.languages": ["ru", "ky"], "stop.topics": ["Медицинские рекомендации"]},
                    "services": [{"id": str(service.pk), "name": title, "synonyms": [], "priceType": "exact", "priceMin": price,
                                  "currency": "KGS", "active": True}],
                    "faq": [], "staff": [],
                    "branches": [{"id": str(branch.pk), "name": "Центр", "address": branch.address, "hours": HOURS}],
                },
            )
            number = m.PhoneNumber(company=company, e164=spec["e164"], branch=branch)
        # The cabinet always edits a draft that follows the published version.
        m.Questionnaire.objects.get_or_create(company=company, status="draft", defaults={"version": 2, "fields": {}})
        number.trunk_id, number.lines = options["trunk"], options["lines"]
        number.save()
        tokens = {}
        for role in ("owner", "admin", "staff", "accountant"):
            email = f"voice.{spec['key']}.{role}@example.com"
            user, _ = get_user_model().objects.get_or_create(username=email, defaults={"email": email, "first_name": role})
            if options["password"]:
                user.set_password(options["password"])
                user.save()
            m.Membership.objects.get_or_create(company=company, user=user, defaults=dict(
                role=role, permissions={"demo_password_login": True} if role == "owner" else {}))
            tokens[role] = issue_session(user, verified=True)
        return {"companyId": str(company.pk), "e164": spec["e164"], "staff": spec["staff"], "tokens": tokens}
