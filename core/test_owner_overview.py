"""PRE-9-011/012: real dashboard projection, no side effects or additional permissions."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .business_onboarding_models import BusinessOnboarding
from .middleware import set_tenant
from .platform_access import PREFIX
from .platform5.moderation_fixture import seed_moderation
from .platform5.moderation_models import ModerationReviewEvent
from .platform5.plan_fixture import seed_plan_fixture
from .platform5.plans_models import CompanyPlanAccess


OVERVIEW = "/api/v1/read/getOverview/"
WIZARD = "/api/v1/business/onboarding/"
REVIEW = "/api/v1/platform-management/moderation/"


class OwnerOverviewTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user("owner.overview@example.invalid")
        self.company = m.Company.objects.create(name="Обзор владельца", sphere="service", country="KG",
                                                contact_email="company.overview@example.invalid")
        set_tenant(self.company.pk)
        m.Membership.objects.create(user=self.user, company=self.company, role="owner")
        self.owner = self.client_for(self.user)

    def client_for(self, user):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(user, verified=True))
        return client

    def overview(self, company=None, *, expected=200):
        company = company or self.company
        with CaptureQueriesContext(connection) as queries:
            response = self.owner.get(OVERVIEW, HTTP_X_COMPANY_ID=str(company.pk))
        self.assertEqual(response.status_code, expected)
        operations = [q["sql"].lstrip().split()[0].upper() for q in queries]
        self.assertFalse(set(operations) & {"INSERT", "UPDATE", "DELETE"})
        if expected == 200:
            self.assertIn("no-store", response["Cache-Control"])
        return response.data

    def test_empty_company_and_real_wizard_progress_are_independent_of_call_volume(self):
        empty = m.Company.objects.create(name="Только что созданная компания")
        set_tenant(empty.pk)
        m.Membership.objects.create(user=self.user, company=empty, role="owner")
        data = self.overview(empty)
        self.assertEqual(data["moderation"], {"state":"draft", "stateLabel":"Черновик"})
        # The default sphere is the only completed step on this fixture.
        self.assertEqual(data["onboarding"], {"currentStep":1, "progress":8})
        self.assertTrue(data["firstWeek"])
        set_tenant(empty.pk)
        m.Call.objects.bulk_create([m.Call(company=empty, caller="fixture", state="ended",
                                           ended_at=timezone.now()) for _ in range(11)])
        moved = self.overview(empty)
        self.assertFalse(moved["firstWeek"])
        self.assertEqual(moved["onboarding"], data["onboarding"])
        set_tenant(empty.pk)
        for model in [BusinessOnboarding, m.Questionnaire, ModerationReviewEvent, m.Moderation]:
            self.assertFalse(model.objects.filter(company=empty).exists())
        saved = self.owner.patch(WIZARD, {"revision":0, "step":3, "company":{
            "country":"kg", "contactEmail":"empty.overview@example.invalid"
        }}, HTTP_X_COMPANY_ID=str(empty.pk), format="json")
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(self.overview(empty)["onboarding"], {"currentStep":3, "progress":saved.data["progress"]})
        self.assertGreater(saved.data["progress"], data["onboarding"]["progress"])
        self.assertEqual(self.overview()["onboarding"]["currentStep"], 1)
        self.assertEqual(self.overview(empty)["onboarding"]["currentStep"], 3)

    def test_same_session_only_shows_owner_fields_in_its_current_live_company(self):
        self.assertEqual(self.overview()["moderation"]["state"], "draft")
        for role, status in [("admin",200), ("staff",403), ("accountant",403)]:
            with self.subTest(role=role):
                other = m.Company.objects.create(name="Роль " + role)
                set_tenant(other.pk)
                member = m.Membership.objects.create(user=self.user, company=other, role=role,
                    permissions={"integrations":True, "edit_questionnaire":True} if role == "admin" else {})
                data = self.overview(other, expected=status)
                self.assertNotIn("onboarding", data)
                self.assertNotIn("moderation", data)
                if role == "admin":
                    self.assertIn("kpi", data)
                    set_tenant(other.pk)
                    self.assertFalse(m.Questionnaire.objects.filter(company=other).exists())
                set_tenant(other.pk)
                member.disabled_at = timezone.now()
                member.save(update_fields=["disabled_at"])
                self.overview(other, expected=404)
                self.assertIn("onboarding", self.overview())

    def test_dashboard_follows_both_owner_workflows_without_activating_a_plan(self):
        seed_moderation(self.company, self.user)
        moderator = get_user_model().objects.create_user("reviewer.overview@example.invalid", is_staff=True)
        moderator.groups.add(Group.objects.get(name=PREFIX+"moderator"))
        staff = self.client_for(moderator)
        header = {"HTTP_X_COMPANY_ID":str(self.company.pk)}

        def check(step, expected_state):
            wizard = self.owner.get(WIZARD, **header)
            review = self.owner.get(REVIEW+"owner/", **header)
            self.assertEqual((wizard.status_code, review.status_code), (200,200))
            data = self.overview()
            self.assertEqual(data["onboarding"], {"currentStep":step, "progress":wizard.data["progress"]})
            self.assertEqual(step, wizard.data["currentStep"])
            self.assertEqual(data["moderation"], {"state":expected_state, "stateLabel":review.data["stateLabel"]})
            self.assertEqual(expected_state, review.data["state"])
            self.assertNotIn("corrected.overview@example.invalid", str(data))
            self.assertNotIn("Примечание для владельца", str(data))
            self.assertEqual(data["status"]["aiMode"], "off")
            return review.data

        def action(current, name, **extra):
            result = self.owner.post(REVIEW+"owner/", {"revision":current["revision"], "action":name, **extra},
                                     format="json", **header)
            self.assertEqual(result.status_code, 200)

        def decide(current, name):
            checks = dict.fromkeys(current["checks"], True) if name == "approved" else {}
            result = staff.post(REVIEW+f"{self.company.pk}/decision/", {
                "decision":name, "revision":current["revision"], "reason":"Synthetic overview review",
                "note":"Примечание для владельца", "checklist":checks
            }, format="json", **header)
            self.assertEqual(result.status_code, 200)
            self.assertFalse(result.data["externalActivation"])

        action(check(11, "draft"), "prepare")
        action(check(11, "preparing"), "submit")
        decide(check(12, "queued"), "changes_requested")
        action(check(12, "changes_requested"), "correct", contactEmail="corrected.overview@example.invalid",
               note="Исправлен рабочий адрес")
        action(check(12, "changes_requested"), "submit")
        decide(check(12, "queued"), "approved")
        check(12, "approved")
        set_tenant(self.company.pk)
        self.assertFalse(CompanyPlanAccess.objects.filter(company=self.company).exists())
        self.assertFalse(m.Subscription.objects.filter(company=self.company).exists())
        self.assertFalse(m.PhoneNumber.objects.filter(company=self.company).exists())
        self.assertFalse(m.Integration.objects.filter(company=self.company, status="connected").exists())
        self.assertEqual(self.overview()["onboarding"]["progress"], 100)
        # A subsequent change to the knowledge source affects readiness, not the historical decision.
        set_tenant(self.company.pk)
        m.Faq.objects.filter(company=self.company).update(active=False)
        updated = self.overview()
        self.assertEqual(updated["moderation"]["state"], "approved")
        self.assertLess(updated["onboarding"]["progress"], 100)

    def test_active_access_is_not_an_approval_or_consent_to_connect_ai(self):
        version = seed_plan_fixture(self.company, self.user)
        now = timezone.now()
        CompanyPlanAccess.objects.create(company=self.company, version=version, active=True,
            starts_at=now-timedelta(days=1), ends_at=now+timedelta(days=1))
        data = self.overview()
        self.assertEqual(data["moderation"]["state"], "draft")
        self.assertLess(data["onboarding"]["progress"], 100)
        self.assertEqual(data["status"]["aiMode"], "off")

    def test_published_only_company_stays_read_only_and_snapshot_limit_is_not_zero_progress(self):
        seed_moderation(self.company, self.user)
        m.Questionnaire.objects.filter(company=self.company, status="draft").update(status="archived")
        data = self.overview()
        self.assertEqual(data["onboarding"], {"currentStep":11, "progress":91})
        self.assertEqual(data["status"]["lastPublish"]["version"], 1)
        with patch("core.business_knowledge.knowledge_snapshot", side_effect=ValidationError("Snapshot limit")):
            missing = self.overview()
        self.assertIsNone(missing["onboarding"])
        self.assertNotIn("Snapshot limit", str(missing))
        self.assertEqual(missing["moderation"]["state"], "draft")
        set_tenant(self.company.pk)
        self.assertFalse(m.Questionnaire.objects.filter(company=self.company, status="draft").exists())

    def test_new_company_layout_badges_do_not_initialize_questionnaire(self):
        import base64
        import secrets
        from .auth import cipher
        from .identity_models import VerifiedContact

        self.user.email = self.user.username
        self.user.save(update_fields=["email"])
        VerifiedContact.objects.create(user=self.user, channel="email", value=self.user.email)
        secret = base64.b32encode(secrets.token_bytes(20))
        m.MFADevice.objects.create(user=self.user, confirmed=True, encrypted_secret=cipher().encrypt(secret).decode())
        created = self.owner.post("/api/v1/org/companies/", {
            "name":"Новая компания без черновика", "country":"KG", "timezone":"Asia/Bishkek"
        }, format="json")
        self.assertEqual(created.status_code, 201)
        cid = created.data["id"]
        headers = {"HTTP_X_COMPANY_ID":str(cid)}
        set_tenant(cid)
        self.assertFalse(m.Questionnaire.objects.filter(company_id=cid).exists())

        def read(client, name):
            with CaptureQueriesContext(connection) as queries:
                result = client.get(f"/api/v1/read/{name}/", **headers)
            self.assertEqual(result.status_code, 200)
            self.assertFalse({"INSERT", "UPDATE", "DELETE"} & {
                item["sql"].lstrip().split()[0].upper() for item in queries})
            return result.data

        empty = {"kbLow":True, "newUnassignedLeads":0, "unansweredCount":0}
        self.assertEqual(read(self.owner, "getSidebarStats"), empty)
        self.assertEqual(read(self.owner, "getOverview")["moderation"]["state"], "draft")
        # Other Django reads performed by the main page and its surrounding layout.
        for name in ("getCompany", "getBranches", "getNotifications", "getMembers", "getUsage",
                     "getIntegrations", "getCurrentPlan", "listConversations"):
            read(self.owner, name)
        self.assertEqual(read(self.owner, "getSidebarStats"), empty)
        set_tenant(cid)
        self.assertFalse(m.Questionnaire.objects.filter(company_id=cid).exists())
        m.Lead.objects.create(company_id=cid, number=1, title="Без назначения", type="other")
        m.Unanswered.objects.create(company_id=cid, text="Вопрос для проверки")
        counts = {"kbLow":True, "newUnassignedLeads":1, "unansweredCount":1}
        self.assertEqual(read(self.owner, "getSidebarStats"), counts)
        for role in ("admin", "staff", "accountant"):
            set_tenant(cid)
            user = get_user_model().objects.create_user(f"sidebar.{role}@example.invalid")
            m.Membership.objects.create(company_id=cid, user=user, role=role)
            actor = self.client_for(user)
            if role == "admin":
                self.assertNotIn("onboarding", read(actor, "getOverview"))
            self.assertEqual(read(actor, "getSidebarStats"), counts if role == "admin" else {**empty, "kbLow":False})
        set_tenant(cid)
        self.assertFalse(m.Questionnaire.objects.filter(company_id=cid).exists())
        self.assertFalse(BusinessOnboarding.objects.filter(company_id=cid).exists())
        # Explicitly entering the editor retains its established initialization behavior.
        for _ in range(2):
            self.assertEqual(self.owner.get("/api/v1/read/getQuestionnaire/", **headers).status_code, 200)
        set_tenant(cid)
        self.assertEqual(m.Questionnaire.objects.filter(company_id=cid, status="draft").count(), 1)
