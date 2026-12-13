from io import StringIO
from unittest.mock import patch

import pyotp
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from core import models as m
from core.auth import digest, issue_session, requires_mfa


@override_settings(DEBUG=False, ALLOW_DEMO_PASSWORD_LOGIN=True)
class ProvisionDemoTests(TestCase):
    def provision(self):
        with patch.dict("os.environ", {"PROVISION_PASSWORD": "Demo-test-password-2026"}):
            call_command("provision_demo", stdout=StringIO())

    def setUp(self):
        self.provision()
        self.user = get_user_model().objects.get(email="demo.owner@example.com")
        self.member = m.Membership.objects.get(user=self.user)
        self.company = self.member.company

    def login(self):
        client = APIClient()
        credentials = {"email": self.user.email, "password": "Demo-test-password-2026"}
        first = client.post("/api/v1/auth/login/", credentials, format="json")
        self.assertEqual(first.status_code, 200)
        self.assertTrue(first.data["mfaRequired"])
        totp = pyotp.TOTP(first.data["setupSecret"])
        otp = totp.now()
        second = client.post("/api/v1/auth/mfa/verify/", {
            "challengeId": first.data["challengeId"], "otp": otp
        }, format="json")
        # An OTP generated at the end of a 30-second interval can expire while
        # the test client handles the request. Retry only after a real rollover.
        if second.status_code == 400 and totp.now() != otp:
            second = client.post("/api/v1/auth/mfa/verify/", {
                "challengeId": first.data["challengeId"], "otp": totp.now()
            }, format="json")
        self.assertEqual(second.status_code, 200)
        client.credentials(HTTP_AUTHORIZATION="Bearer " + second.data["token"])
        return client

    def test_owner_login_and_every_cabinet_read(self):
        self.assertEqual(self.member.role, "owner")
        self.assertFalse(self.user.is_staff)
        client = self.login()
        self.assertEqual(client.get("/api/v1/auth/session/").data["member"]["role"], "owner")
        for name in ("getCompany", "getMembers", "getBranches", "listCalls", "listLeads",
                     "listContacts", "getInvoices", "getIntegrations", "getAudit", "getCalendar",
                     "listConversations", "getQuestionnaire", "getAssistant", "getCurrentPlan",
                     "getUsage", "getNotifications", "getNotificationPrefs", "getOverview", "getAnalytics"):
            with self.subTest(name=name):
                response = client.get(f"/api/v1/read/{name}/")
                self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(m.Questionnaire.objects.filter(company=self.company, status="published").exists())
        self.assertTrue(m.Questionnaire.objects.filter(company=self.company, status="draft").exists())
        self.assertEqual(self.company.ai_mode, "off")
        self.assertFalse(m.PhoneNumber.objects.exists())
        self.assertFalse(m.Outbox.objects.exists())

    def test_owner_can_edit_and_save_widget_messages_locally(self):
        client = self.login()

        def command(name, *args):
            response = client.post(f"/api/v1/commands/{name}/", {"args": list(args)}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            return response

        command("setField", "company.description", "Изменено владельцем")
        command("publishQuestionnaire")
        command("updateCompany", {"name": "Демо для клиента"})
        contact = m.Contact.objects.filter(company=self.company).first()
        command("updateContact", str(contact.pk), {"notes": "Заметка владельца"})
        lead = m.Lead.objects.filter(company=self.company, status="new").first()
        command("updateLead", str(lead.pk), {"status": "in_progress"})
        service = m.Service.objects.filter(company=self.company).first()
        response = client.patch(f"/api/v1/services/{service.pk}/", {"name": "Изменённая услуга"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        conv = m.Conversation.objects.get(company=self.company)
        command("sendMessage", str(conv.pk), {"body": "Сообщение из кабинета"})
        self.assertTrue(conv.messages.filter(body="Сообщение из кабинета", status="saved_local").exists())
        response = client.post("/api/v1/resources/", {"name": "Новый пост", "kind": "room"}, format="json")
        self.assertEqual(response.status_code, 201, response.data)

    def test_repeat_preserves_password_and_edits(self):
        self.company.name = "Изменённое название"
        self.company.save()
        original_password = self.user.password
        self.provision()
        self.company.refresh_from_db()
        self.user.refresh_from_db()
        self.assertEqual(self.user.password, original_password)
        self.assertEqual(self.company.name, "Изменённое название")
        self.assertEqual(m.Company.objects.count(), 1)
        self.assertEqual(m.Contact.objects.count(), 6)
        self.assertEqual(m.Subscription.objects.count(), 1)
        self.assertEqual(m.Invoice.objects.count(), 1)

    def test_existing_account_is_never_promoted_or_replaced(self):
        user = get_user_model().objects.create_user(username="existing@example.com", email="existing@example.com")
        with self.assertRaises(CommandError):
            call_command("provision_demo", email=user.email, stdout=StringIO())
        self.assertFalse(m.Membership.objects.filter(user=user).exists())
        self.assertEqual(m.Company.objects.count(), 1)

    def enable_password_login(self):
        call_command("provision_demo", email=self.user.email, password_only=True, stdout=StringIO())

    def test_password_only_login_with_existing_mfa_device_and_owner_access(self):
        self.login()  # An already enrolled device does not block demo login.
        self.enable_password_login()
        client = APIClient()
        response = client.post("/api/v1/auth/login/", {
            "email": self.user.email, "password": "Demo-test-password-2026"
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn("token", response.data)
        self.assertNotIn("mfaRequired", response.data)
        self.assertFalse(m.AccessSession.objects.get(token_hash=digest(response.data["token"])).mfa_verified)
        client.credentials(HTTP_AUTHORIZATION="Bearer " + response.data["token"])
        self.assertEqual(client.get("/api/v1/auth/session/").status_code, 200)
        response = client.post("/api/v1/commands/setField/", {
            "args": ["company.description", "Вход без 2FA работает"]
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def test_demo_exception_does_not_bypass_other_ownership_or_platform_mfa(self):
        self.enable_password_login()
        other = m.Company.objects.create(name="Рабочая компания")
        membership = m.Membership.objects.create(company=other, user=self.user, role="owner")
        self.assertTrue(requires_mfa(self.user))
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(self.user))
        self.assertEqual(client.get("/api/v1/auth/session/").status_code, 401)
        membership.delete()
        self.user.is_staff = True
        self.user.save()
        self.assertTrue(requires_mfa(self.user))

    def test_password_only_option_refuses_an_unmarked_owner(self):
        user = get_user_model().objects.create_user(
            username="unmarked@example.com", email="unmarked@example.com"
        )
        member = m.Membership.objects.create(company=self.company, user=user, role="owner")
        with self.assertRaises(CommandError):
            call_command("provision_demo", email=user.email, password_only=True, stdout=StringIO())
        member.refresh_from_db()
        self.assertNotIn("demo_password_login", member.permissions)
