import uuid

from django.core.management.base import BaseCommand, CommandError
from django.db import IntegrityError, transaction
from rest_framework.exceptions import ValidationError

from core import models as m
from core.middleware import set_tenant
from core.serializers import phone
from core.voice_status import ADMISSION_TEXT, activation_reasons


class Command(BaseCommand):
    """Binds a real number to a company and a SIP trunk. Works under the runtime role: RLS stays in force."""

    help = "Register a phone number of a company on a SIP trunk and, optionally, the staff phone for transfers."

    def add_arguments(self, parser):
        parser.add_argument("--company-id", required=True)
        parser.add_argument("--e164", required=True, help="number that the operator sends in the call, +996...")
        parser.add_argument("--trunk", required=True, help="equal to VOICE_TRUNK_ID")
        parser.add_argument("--lines", type=int, default=1)
        parser.add_argument("--operator", default="")
        parser.add_argument("--staff-name", default="")
        parser.add_argument("--staff-phone", default="", help="E.164 phone that takes transfers")

    def handle(self, *args, **options):
        try:
            company_id, e164 = uuid.UUID(options["company_id"]), phone(options["e164"])
            staff_phone = phone(options["staff_phone"]) if options["staff_phone"] else ""
        except (ValueError, ValidationError):
            raise CommandError("Проверьте company-id (UUID) и номера в формате +996555123456.")
        if options["lines"] < 1:
            raise CommandError("lines должно быть не меньше 1.")
        try:
            with transaction.atomic():
                set_tenant(company_id)
                company = m.Company.objects.filter(pk=company_id).first()
                if not company:
                    raise CommandError("Компания не найдена.")
                number, created = m.PhoneNumber.objects.get_or_create(company=company, e164=e164)
                number.trunk_id, number.lines = options["trunk"], options["lines"]
                number.operator = options["operator"] or number.operator
                number.save()
                if staff_phone:
                    m.Staff.objects.update_or_create(
                        company=company, name=options["staff_name"] or "Администратор", defaults={"transfer_phone": staff_phone})
                reasons = activation_reasons(company)
        except IntegrityError:
            raise CommandError("Этот номер уже принадлежит другой компании.")
        self.stdout.write(f"{'добавлен' if created else 'обновлён'}: {e164}, транк {number.trunk_id}, линий {number.lines}")
        for reason in reasons:
            self.stdout.write(f"  звонки пока не принимаются: {ADMISSION_TEXT.get(reason, reason)}")
