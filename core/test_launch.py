"""B01: the cabinet shows facts. Launch checklist, moderation requests and transfer analytics."""

from django.test import TestCase, override_settings
from django.utils import timezone

from . import models as m
from .tests import BusinessAPITests as Base


@override_settings(SECURE_SSL_REDIRECT=False)
class LaunchTests(TestCase):
    # The same company, users and helpers as in the business tests, without running those again.
    setUp, login, cmd, read, complete_kb = Base.setUp, Base.login, Base.cmd, Base.read, Base.complete_kb

    def steps(self):
        response = self.read("getLaunch")
        self.assertEqual(response.status_code, 200)
        return response.data, {x["key"]: x["done"] for x in response.data["steps"]}

    def test_new_company_has_nothing_done_and_no_invented_data(self):
        data, steps = self.steps()
        self.assertEqual({k for k, done in steps.items() if done}, {"team"})
        self.assertEqual((data["threshold"], data["moderation"]["status"], data["ready"]), (70, "none", False))
        self.assertEqual(self.read("getQuestionnaire").data["fields"], {})

    def test_submission_requires_published_questionnaire_and_is_idempotent(self):
        self.complete_kb()
        response = self.cmd("submitModeration")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(m.Moderation.objects.filter(company=self.a).exists())
        self.assertEqual(self.cmd("publishQuestionnaire").status_code, 200)
        self.assertTrue(self.steps()[1]["publish"])
        for _ in range(2):
            self.assertEqual(self.cmd("submitModeration").data["status"], "queued")
        self.assertEqual(m.Moderation.objects.filter(company=self.a).count(), 1)
        self.a.refresh_from_db()
        self.assertEqual(self.a.status, "moderation")
        self.assertEqual(m.Audit.objects.filter(company=self.a, action="moderation.submit").count(), 1)
        self.assertFalse(self.steps()[1]["moderation"])

    def test_returned_request_shows_reason_and_can_be_sent_again(self):
        self.complete_kb()
        self.cmd("publishQuestionnaire")
        self.cmd("submitModeration")
        m.Moderation.objects.filter(company=self.a).update(status="returned", reason="Уточните цены")
        moderation = self.steps()[0]["moderation"]
        self.assertEqual((moderation["status"], moderation["reason"]), ("returned", "Уточните цены"))
        self.assertEqual(self.cmd("submitModeration").data["status"], "queued")
        m.Moderation.objects.filter(company=self.a, status="queued").update(status="approved")
        self.assertTrue(self.steps()[1]["moderation"])
        self.assertEqual(self.cmd("submitModeration").data["status"], "approved")
        self.assertEqual(m.Moderation.objects.filter(company=self.a).count(), 2)

    def test_only_owner_submits_and_staff_sees_no_checklist(self):
        self.login(self.staff)
        self.assertEqual(self.cmd("submitModeration").status_code, 403)
        self.assertEqual(self.read("getLaunch").status_code, 403)
        overview = self.read("getOverview")
        self.assertEqual(overview.status_code, 200)
        self.assertIsNone(overview.data["launch"])
        self.login(self.accountant)
        self.assertEqual(self.read("getLaunch").status_code, 403)

    def test_booking_rules_are_required_only_when_the_assistant_books(self):
        booking = {"booking.order", "booking.cancel"}
        data = self.steps()[0]
        self.assertFalse(booking & set(data["requiredFields"]) or booking & set(data["missingRequired"]))
        m.Assistant.objects.update_or_create(company=self.a, defaults={"settings": {"mode": "booking"}})
        data = self.steps()[0]
        self.assertTrue(booking <= set(data["requiredFields"]) and booking <= set(data["missingRequired"]))

    def test_other_company_does_not_affect_checklist(self):
        m.Moderation.objects.create(company=self.b, status="approved")
        self.assertEqual(self.steps()[0]["moderation"]["status"], "none")

    def test_analytics_counts_answered_transfers(self):
        for status in ["answered", "no_answer"]:
            call = m.Call.objects.create(
                company=self.a, caller="+996555000111", started_at=timezone.now(), transferred=True)
            m.CallTransfer.objects.create(company=self.a, call=call, target_e164="+996555000222", status=status)
        transfers = self.read("getAnalytics").data["transfers"]
        self.assertEqual((transfers["total"], transfers["answered"]), (2, 1))



del Base  # otherwise the runner collects the whole base suite a second time
