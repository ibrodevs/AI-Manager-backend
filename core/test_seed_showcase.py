from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from core import models as m


class SeedShowcaseTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="test@example.com", email="test@example.com", password="test-password"
        )
        self.company = m.Company.objects.create(name="Тестовая компания")
        m.Membership.objects.create(company=self.company, user=self.user, role="admin")
        self.other = m.Company.objects.create(name="Чужая компания")

    def run_seed(self, apply=False, company=None):
        options = {"email": self.user.email, "company_id": str((company or self.company).pk), "stdout": StringIO()}
        if apply:
            options["apply"] = True
        call_command("seed_showcase", **options)

    def test_dry_run_and_tenant_scope(self):
        self.run_seed()
        self.assertFalse(m.Contact.objects.filter(company=self.company).exists())
        with self.assertRaises(CommandError):
            self.run_seed(apply=True, company=self.other)
        self.assertFalse(m.Contact.objects.filter(company=self.other).exists())

    def test_apply_is_idempotent_and_keeps_real_state(self):
        self.run_seed(apply=True)
        self.run_seed(apply=True)
        self.assertEqual(m.Contact.objects.filter(company=self.company).count(), 6)
        self.assertEqual(m.Lead.objects.filter(company=self.company).count(), 6)
        self.assertEqual(m.Call.objects.filter(company=self.company).count(), 10)
        self.assertEqual(m.Conversation.objects.filter(company=self.company).count(), 1)
        self.assertEqual(m.Message.objects.filter(company=self.company).count(), 3)
        self.assertEqual(m.Appointment.objects.filter(company=self.company).count(), 5)
        self.assertGreaterEqual(m.Questionnaire.objects.get(company=self.company).completeness, 80)
        self.assertEqual(m.Conversation.objects.get(company=self.company).state, "operator")
        self.assertTrue(all(row.channels == ["phone"] for row in m.Contact.objects.filter(company=self.company)))
        self.company.refresh_from_db()
        self.assertEqual(self.company.ai_mode, "off")
        self.assertFalse(m.PhoneNumber.objects.filter(company=self.company).exists())
        self.assertFalse(m.Subscription.objects.filter(company=self.company).exists())
