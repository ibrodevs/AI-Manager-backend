"""Create an isolated, editable client showcase without changing existing accounts."""

import os
import secrets
from datetime import timedelta
from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.core.exceptions import ValidationError
from django.db import connection, transaction
from django.utils import timezone

from core import models as m, services as s
from core.middleware import set_tenant


MARKER = "demo.provisioned.v1"


class Command(BaseCommand):
    help = "Create a separate demo owner and populated company; repeat runs preserve edits and password."

    def add_arguments(self, parser):
        parser.add_argument("--email", default="demo.owner@example.com")
        parser.add_argument("--password-only", action="store_true",
                            help="Allow password-only login for this provisioned demo owner.")

    @transaction.atomic
    def handle(self, *args, **options):
        # Provisioning creates the tenant itself, so no tenant ID exists yet.
        # Scope this operator access to the current transaction on PostgreSQL.
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config('app.platform_admin', 'true', true)")
        email = options["email"].strip().lower()
        try:
            validate_email(email)
        except ValidationError as exc:
            raise CommandError("Provide a valid email.") from exc
        users = get_user_model().objects
        existing = users.filter(username__iexact=email).first() or users.filter(email__iexact=email).first()
        if existing:
            member = m.Membership.objects.filter(user=existing, role="owner", disabled_at=None).first()
            if member:
                set_tenant(member.company_id)
            if not member or not m.Audit.objects.filter(
                company_id=member.company_id, action=MARKER, actor_name=email
            ).exists():
                raise CommandError("Account already exists and is not this demo owner. Choose another email.")
            if options["password_only"]:
                self.enable_password_login(member)
            self.stdout.write(f"Demo already exists. Company: {member.company_id}\nEmail: {email}\nPassword and edits retained.")
            return

        password = os.getenv("PROVISION_PASSWORD") or secrets.token_urlsafe(20)
        user = users.create_user(username=email, email=email, password=password,
                                 first_name="Демо", last_name="Владелец")
        company = m.Company.objects.create(name="Демо: автосервис «Мотор»", sphere="autoservice")
        set_tenant(company.pk)
        member = m.Membership.objects.create(company=company, user=user, role="owner")
        if options["password_only"]:
            self.enable_password_login(member)
        call_command("seed_showcase", email=email, company_id=str(company.pk), apply=True, stdout=self.stdout)
        ctx = SimpleNamespace(company=company, member=member, user=user, META={})
        # The published version powers assistant tests; the next draft remains editable.
        s.publish(ctx)
        now = timezone.now()
        plan = {**s.DEFAULT_PLAN, "key": "demo", "name": "Демонстрационный (без оплаты)",
                "minutes": 500, "aiDialogs": 1000, "lines": 1}
        m.Subscription.objects.create(company=company, plan=plan, period_start=now - timedelta(days=7),
                                      period_end=now + timedelta(days=30), minutes_total=500,
                                      dialogs_total=1000, lines_total=1)
        m.Invoice.objects.create(company=company, number="DEMO-001", period_start=now,
                                 period_end=now + timedelta(days=30), amount_minor=0, status="draft")
        m.Unanswered.objects.create(company=company, text="ДЕМО: Можно ли оставить автомобиль на ночь?", count=3)
        ticket = m.Ticket.objects.create(company=company, doctor="Специалист (демо)",
                                         specialty="Демонстрационный приём", starts_at=now + timedelta(days=2),
                                         opens_at=now - timedelta(hours=1), status="open")
        m.Waitlist.objects.create(company=company, scope=ticket.specialty,
                                  contact_name="Айман (демо)", contact_phone="+12025550101", position=1)
        for kind in ("lead_new", "lead_urgent", "complaint", "call_missed", "limit_80",
                     "integration_error", "payment_due", "kb_published"):
            m.Preference.objects.create(company=company, user=user, kind=kind, channels=["app"])
        for call in m.Call.objects.filter(company=company).exclude(outcome="missed"):
            call.turns = [
                {"seq": 1, "speaker": "ai", "startMs": 0, "endMs": 4500,
                 "text": "ДЕМО: Здравствуйте! Я AI-ассистент автосервиса. Чем помочь?"},
                {"seq": 2, "speaker": "caller", "startMs": 5000, "endMs": 8500,
                 "text": f"ДЕМО: {call.summary}"},
                {"seq": 3, "speaker": "ai", "startMs": 9000, "endMs": 14000,
                 "text": "ДЕМО: Передам информацию администратору для подтверждения."},
            ]
            call.assignee = user
            call.save(update_fields=["turns", "assignee"])
        # An open widget dialog accepts real local messages, without a paid provider.
        conv = m.Conversation.objects.get(company=company, external_id="showcase-seed-v1-chat-1")
        conv.state, conv.assignee, conv.needs_human, conv.unread = "operator", user, True, 1
        conv.save()
        m.Audit.objects.create(company=company, actor_name=email, action=MARKER, entity=str(company.pk),
                               detail="Вымышленные данные для демонстрации кабинета")
        self.stdout.write(self.style.SUCCESS(f"Demo owner ready. Company: {company.pk}\nEmail: {email}"))
        if not os.getenv("PROVISION_PASSWORD"):
            self.stdout.write(f"One-time generated password: {password}")
        if not options["password_only"]:
            self.stdout.write("Owner TOTP enrolment is required on first login.")
        self.stdout.write("AI and real phone lines remain off.")

    def enable_password_login(self, member):
        member.permissions = {**member.permissions, "demo_password_login": True}
        member.save(update_fields=["permissions"])
        m.Audit.objects.create(company_id=member.company_id, actor_name=member.user.email,
                               action="demo.password_login", entity=str(member.pk))
        self.stdout.write("Password-only login enabled for this demo owner. Existing password retained.")
