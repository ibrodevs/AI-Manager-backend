"""B02: moderation queue, decisions, owner notification and the effect on the voice line."""

import os
from datetime import timedelta
from importlib import import_module
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pyotp
from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.test import Client, TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from . import models as m, moderation
from .auth import cipher
from .tests import BusinessAPITests as Base


@override_settings(SECURE_SSL_REDIRECT=False)
class ModerationTests(TestCase):
    base_setup, login, cmd, read, complete_kb = Base.setUp, Base.login, Base.cmd, Base.read, Base.complete_kb

    def setUp(self):
        self.base_setup()
        self.moderator = get_user_model().objects.create_superuser(
            username="moderator@example.com", email="moderator@example.com", password="Strong-pass-9238")

    def submit(self):
        self.complete_kb()
        self.assertEqual(self.cmd("publishQuestionnaire").status_code, 200)
        self.assertEqual(self.cmd("submitModeration").status_code, 200)
        return m.Moderation.objects.get(company=self.a)

    def state(self):
        return self.read("getLaunch").data["moderation"]

    def console(self):
        secret = pyotp.random_base32()
        m.MFADevice.objects.create(user=self.moderator, confirmed=True, encrypted_secret=cipher().encrypt(secret.encode()).decode())
        client = Client()
        response = client.post("/admin/login/?next=/admin/", {
            "username": self.moderator.username, "password": "Strong-pass-9238", "otp": pyotp.TOTP(secret).now()})
        self.assertEqual(response.status_code, 302)
        return client

    def test_full_path_return_resubmit_approve(self):
        item = self.submit()
        self.assertEqual(item.version, 1)
        moderation.decide(item.pk, self.moderator, "return", "Уточните цены на услуги")
        state = self.state()
        self.assertEqual((state["status"], state["reason"]), ("returned", "Уточните цены на услуги"))
        note = m.Notification.objects.get(company=self.a, kind="moderation")
        self.assertEqual((note.user, note.body, note.href), (self.owner, "Уточните цены на услуги", "/onboarding/10"))
        self.assertEqual(self.cmd("publishQuestionnaire").status_code, 200)
        self.assertEqual(self.cmd("submitModeration").data["status"], "queued")
        again = m.Moderation.objects.get(company=self.a, status="queued")
        self.assertEqual(again.version, 2)
        moderation.decide(again.pk, self.moderator, "approve", version=2)
        state = self.state()
        self.assertEqual((state["status"], [x["status"] for x in state["history"]]), ("approved", ["returned"]))
        self.assertNotIn("moderator@example.com", str(state))
        self.a.refresh_from_db()
        self.assertEqual(self.a.status, "active")
        self.assertEqual(
            list(m.Audit.objects.filter(company=self.a, action__startswith="moderation.").order_by("created_at").values_list("action", flat=True)),
            ["moderation.submit", "moderation.returned", "moderation.submit", "moderation.approved"])

    def test_unapproved_company_cannot_enable_the_line(self):
        item = self.submit()
        reasons = lambda: self.cmd("setAiMode", "on").data["reasons"]
        self.assertIn("moderation_pending", reasons())
        moderation.decide(item.pk, self.moderator, "approve")
        after = reasons()
        self.assertNotIn("moderation_pending", after)
        self.assertNotIn("company_inactive", after)
        # Approval alone is not admission: payment and a number are still required.
        self.assertIn("billing_inactive", after)
        self.assertIn("no_phone", after)
        moderation.reopen(item.pk, self.moderator, "Жалоба на обещания")
        self.assertIn("moderation_pending", reasons())

    def test_reason_is_required_and_decision_is_final_and_idempotent(self):
        item = self.submit()
        for decision in ["return", "reject"]:
            with self.assertRaises(ValidationError):
                moderation.decide(item.pk, self.moderator, decision, "  ")
        for _ in range(2):
            moderation.decide(item.pk, self.moderator, "approve")
        self.assertEqual(m.Notification.objects.filter(company=self.a, kind="moderation").count(), 1)
        self.assertEqual(m.Outbox.objects.filter(company=self.a, idempotency_key__startswith="moderation:").count(), 1)
        with self.assertRaises(ValidationError):
            moderation.decide(item.pk, self.moderator, "return", "Передумали")

    def test_second_moderator_is_told_that_the_reason_was_not_saved(self):
        item = self.submit()
        other = get_user_model().objects.create_superuser(username="other@example.com", email="other@example.com", password="x")
        moderation.decide(item.pk, self.moderator, "return", "Уточните цены")
        moderation.decide(item.pk, self.moderator, "return", "Уточните цены")
        with self.assertRaises(ValidationError):
            moderation.decide(item.pk, other, "return", "Добавьте график")
        item.refresh_from_db()
        self.assertEqual(item.reason, "Уточните цены")

    def test_reopening_tells_the_owner_why_the_line_stopped(self):
        item = self.submit()
        moderation.decide(item.pk, self.moderator, "approve")
        moderation.reopen(item.pk, self.moderator, "Жалоба на обещания")
        note = m.Notification.objects.filter(company=self.a, kind="moderation").latest("created_at")
        self.assertEqual((note.title, note.body), ("Решение по анкете пересматривается", "Жалоба на обещания"))

    def test_migration_keeps_only_a_request_that_is_the_latest_record(self):
        module = import_module("core.migrations.0017_moderation_decisions")
        now = timezone.now()
        make = lambda company, status, days: m.Moderation.objects.create(company=company, status=status, created_at=now - timedelta(days=days))
        stale, approved = make(self.a, "queued", 3), make(self.a, "approved", 1)
        unknown, opened = make(self.b, "на доработке", 2), make(self.b, "queued", 1)
        module.normalise(apps, SimpleNamespace(connection=SimpleNamespace(vendor="test")))
        states = []
        for item in [stale, approved, unknown, opened]:
            item.refresh_from_db()
            states.append(item.status)
        self.assertEqual(states, ["superseded", "approved", "returned", "queued"])

    def test_version_changed_while_reviewing_is_not_approved(self):
        item = self.submit()
        self.assertEqual(self.cmd("publishQuestionnaire").status_code, 200)
        with self.assertRaises(ValidationError):
            moderation.decide(item.pk, self.moderator, "approve", version="1")
        # The page was opened before the first publication and carries no version at all.
        with self.assertRaises(ValidationError):
            moderation.decide(item.pk, self.moderator, "approve", version="")
        item.refresh_from_db()
        self.assertEqual(item.status, "queued")

    def test_rejected_company_cannot_resubmit_until_reopened(self):
        item = self.submit()
        moderation.decide(item.pk, self.moderator, "reject", "Запрещённая категория")
        self.assertEqual(self.cmd("submitModeration").status_code, 400)
        self.assertEqual(self.state()["reason"], "Запрещённая категория")
        moderation.reopen(item.pk, self.moderator, "Документы получены")
        self.assertEqual(self.state()["status"], "queued")

    def test_moderation_never_unblocks_a_suspended_company(self):
        item = self.submit()
        m.Company.objects.filter(pk=self.a.pk).update(status="suspended")
        moderation.decide(item.pk, self.moderator, "approve")
        self.a.refresh_from_db()
        self.assertEqual(self.a.status, "suspended")

    def test_database_allows_one_open_request(self):
        self.submit()
        with self.assertRaises(IntegrityError), transaction.atomic():
            m.Moderation.objects.create(company=self.a, status="queued")
        m.Moderation.objects.create(company=self.b, status="queued")

    def test_publish_error_names_the_missing_fields(self):
        detail = self.cmd("publishQuestionnaire").data["detail"]
        self.assertIn("Название", str(detail))
        self.assertIn("и ещё", str(detail))

    def test_console_queue_and_decision(self):
        item = self.submit()
        old = m.Moderation.objects.create(company=self.b, status="queued")
        m.Moderation.objects.filter(pk=old.pk).update(created_at=timezone.now() - timedelta(days=2))
        client = self.console()
        page = client.get("/admin/core/moderation/")
        self.assertContains(page, "просрочено")
        self.assertEqual([x.pk for x in page.context["cl"].result_list], [old.pk, item.pk])
        url = f"/admin/core/moderation/{item.pk}/"
        page = client.get(url + "change/")
        self.assertContains(page, "Одобрить версию 1")
        self.assertContains(page, "Вопрос 0")
        self.assertEqual(client.get(url + "decide/").status_code, 405)
        client.post(url + "decide/", {"decision": "take"})
        item.refresh_from_db()
        self.assertEqual(item.assigned_to, self.moderator)
        page = client.post(url + "decide/", {"decision": "return", "reason": ""}, follow=True)
        self.assertContains(page, "Укажите причину")
        page = client.post(url + "decide/", {"decision": "return", "reason": "Добавьте <b>график</b>"}, follow=True)
        self.assertContains(page, "Добавьте &lt;b&gt;график&lt;/b&gt;")
        item.refresh_from_db()
        self.assertEqual((item.status, item.decided_by), ("returned", self.moderator))
        self.assertEqual(client.post("/admin/core/moderation/add/", {}).status_code, 403)

    def test_login_page_has_a_field_for_the_required_code(self):
        self.assertContains(Client().get("/admin/login/"), 'name="otp"')

    def test_tenant_users_cannot_decide(self):
        item = self.submit()
        client = Client()
        client.force_login(self.owner)
        self.assertEqual(client.post(f"/admin/core/moderation/{item.pk}/decide/", {"decision": "approve"}).status_code, 302)
        item.refresh_from_db()
        self.assertEqual(item.status, "queued")
        self.assertEqual(self.cmd("decideModeration", str(item.pk), "approve").status_code, 400)

    def test_checks_mark_risks_without_deciding(self):
        item = self.submit()
        m.Company.objects.filter(pk=self.a.pk).update(sphere="clinic")
        self.a.refresh_from_db()
        result = moderation.checks(self.a, moderation.published_version(self.a))
        self.assertTrue(any(not ok and "Чувствительная" in text for ok, text in result))
        item.refresh_from_db()
        self.assertEqual(item.status, "queued")

    def test_pilot_command_is_local_only_and_reaches_the_queue(self):
        args = dict(email="p@example.com", stage="queued", moderator="mod2@example.com", stdout=StringIO())
        with patch.dict(os.environ, {"PROVISION_PASSWORD": "Strong-pass-9238"}):
            with override_settings(DEBUG=False), self.assertRaises(CommandError):
                call_command("seed_pilot", **args)
            with override_settings(DEBUG=True):
                call_command("seed_pilot", **args)
        company = m.Membership.objects.get(user__username="p@example.com").company
        item = m.Moderation.objects.get(company=company)
        self.assertEqual(item.status, "queued")
        self.assertTrue(all(ok for ok, _ in moderation.checks(company, moderation.published_version(company))))


del Base  # otherwise the runner collects the whole base suite a second time
