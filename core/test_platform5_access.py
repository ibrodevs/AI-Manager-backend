from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import DatabaseError, connection, transaction
from django.test import TestCase
from django.utils import timezone
from core.identity_views import fresh_session
from rest_framework.test import APIClient

from core import models as m
from core.auth import issue_session
from core.platform_access import PREFIX
from core.platform5.access import company_scope
from core.platform5.access_models import PlatformOperationAudit

PREFIX_API = "/api/v1/platform-management/control/"
REASON = "OPS-20261212"


class StageFiveAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model()
        cls.owner = users.objects.create_superuser("stage5-root@example.invalid")
        cls.support = users.objects.create_user("stage5-support@example.invalid", is_staff=True)
        cls.moderation = users.objects.create_user("stage5-moderator@example.invalid", is_staff=True)
        cls.sales = users.objects.create_user("stage5-sales@example.invalid", is_staff=True)
        cls.engineer = users.objects.create_user("stage5-engineer@example.invalid", is_staff=True)
        cls.finance = users.objects.create_user("stage5-finance@example.invalid", is_staff=True)
        cls.customer = users.objects.create_user("stage5-customer@example.invalid")
        for user, role in [(cls.support, "support"), (cls.moderation, "moderator"),
                           (cls.sales, "sales"), (cls.engineer, "engineer"), (cls.finance, "finance")]:
            user.groups.add(Group.objects.get(name=PREFIX + role))
        cls.first = m.Company(name="Synthetic First", status="active")
        cls.second = m.Company(name="Synthetic Second", status="active")
        for company in (cls.first, cls.second):
            with company_scope(company.pk):
                company.save()
        with company_scope(cls.first.pk):
            m.Membership.objects.create(company=cls.first, user=cls.customer, role="staff")
            m.Integration.objects.create(company=cls.first, key="fixture", status="unavailable", errors24h=2)
            m.Audit.objects.create(company=cls.first, actor_name="synthetic-private-value",
                                   action="fixture.action", entity="synthetic-private-resource", detail="synthetic-private-detail")

    def client_for(self, user, mfa=True):
        cli = APIClient()
        cli.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(user, mfa))
        return cli

    def test_fresh_roles_and_mfa_required_for_each_operation(self):
        cli = self.client_for(self.customer)
        self.assertEqual(cli.get(PREFIX_API + "me/").status_code, 403)
        self.assertIn(self.client_for(self.owner, False).get(PREFIX_API + "me/").status_code, (401, 403))
        for user, role_expected in [(self.owner, "platform_owner"), (self.support, "support"),
                                    (self.moderation, "moderator"), (self.sales, "sales"),
                                    (self.engineer, "engineer"), (self.finance, "finance")]:
            body = self.client_for(user).get(PREFIX_API + "me/").data["result"]
            self.assertIn(role_expected, body["roles"])
            self.assertFalse(body["tenantAccessGranted"])
        finance = self.client_for(self.finance)
        self.assertEqual(finance.post(PREFIX_API + "accounts/", {"query": "stage5", "reason": REASON}).status_code, 403)
        special = self.client_for(self.support)
        self.support.groups.remove(Group.objects.get(name=PREFIX + "support"))
        self.assertEqual(special.get(PREFIX_API + "me/").status_code, 403)

    def test_scoped_directory_history_diagnostics_and_audit(self):
        owner = self.client_for(self.owner)
        support = self.client_for(self.support)
        company = f"companies/{self.first.pk}/"
        companies = owner.get(PREFIX_API + "companies/?query=Synthetic&limit=1").data["result"]
        self.assertEqual([obj["name"] for obj in companies["items"]], ["Synthetic First"])
        self.assertEqual(companies["nextOffset"], 1)
        self.assertEqual(support.post(PREFIX_API + company + "history/", {}, format="json").status_code, 400)
        history = support.post(PREFIX_API + company + "history/", {"reason": REASON}, format="json")
        self.assertEqual(history.status_code, 200)
        self.assertEqual(history["Cache-Control"], "private, no-store")
        self.assertEqual(history.data["result"]["tenantEvents"][0]["action"], "fixture.action")
        self.assertNotIn(b"synthetic-private-", history.content)
        self.assertTrue(PlatformOperationAudit.objects.filter(action="company.history.read", actor=self.support,
                                                              target_id=self.first.pk, reason=REASON).exists())
        related = support.post(PREFIX_API + f"accounts/{self.customer.pk}/memberships/", {"reason": REASON}, format="json")
        self.assertEqual(related.status_code, 200)
        self.assertEqual([row["companyId"] for row in related.data["result"]["items"]], [str(self.first.pk)])
        engineer = self.client_for(self.engineer)
        health = engineer.post(PREFIX_API + "integrations/", {"companyId": self.first.pk, "reason": REASON}, format="json")
        self.assertEqual(health.status_code, 200)
        self.assertFalse(health.data["result"]["providerVerified"])
        self.assertEqual(health.data["result"]["errorCount"], 2)
        self.assertEqual(engineer.get(PREFIX_API + "companies/").status_code, 403)
        self.assertEqual(support.post(PREFIX_API + "audit/", {"reason": REASON}, format="json").status_code, 403)
        audit = owner.post(PREFIX_API + "audit/", {"reason": REASON}, format="json")
        self.assertEqual(audit.status_code, 200)
        self.assertNotIn(REASON.encode(), audit.content)

    def test_account_revoke_and_role_removal_apply_to_existing_sessions(self):
        owner = self.client_for(self.owner)
        support = self.client_for(self.support)
        engineer = APIClient()
        session = fresh_session(self.engineer, mfa_at=timezone.now())
        engineer.credentials(HTTP_AUTHORIZATION="Bearer " + session["token"])
        customer = self.client_for(self.customer)
        self.assertEqual(support.post(PREFIX_API + f"accounts/{self.engineer.pk}/sessions/revoke/",
                                     {"reason": REASON}, format="json").status_code, 403)
        self.assertEqual(support.post(PREFIX_API + f"accounts/{self.customer.pk}/sessions/revoke/",
                                     {"reason": REASON}, format="json").data["result"]["revoked"], 1)
        self.assertEqual(customer.get("/api/v1/auth/session/").status_code, 401)
        roles = owner.put(PREFIX_API + f"accounts/{self.engineer.pk}/roles/", {"roles": [], "reason": REASON}, format="json")
        self.assertEqual(roles.status_code, 200)
        self.assertEqual(roles.data["result"]["roles"], [])
        self.assertEqual(engineer.get(PREFIX_API + "me/").status_code, 401)
        self.assertEqual(engineer.post("/api/v1/auth/refresh/", {"refreshToken": session["refreshToken"]},
                                       format="json").status_code, 401)
        self.assertEqual(owner.patch(PREFIX_API + f"accounts/{self.owner.pk}/state/",
                                     {"active": False, "reason": REASON}, format="json").status_code, 403)

    def test_company_block_prevents_normal_cabinet_then_restores_access(self):
        moderator = self.client_for(self.moderation)
        member = self.client_for(self.customer)
        status_url = PREFIX_API + f"companies/{self.first.pk}/"
        def leads_status():
            return member.get("/api/v1/leads/", HTTP_X_COMPANY_ID=str(self.first.pk)).status_code
        self.assertEqual(leads_status(), 200)
        self.assertEqual(moderator.patch(status_url, {"status": "suspended", "reason": REASON}, format="json").status_code, 200)
        self.assertEqual(leads_status(), 404)
        self.assertEqual(moderator.patch(status_url, {"status": "active", "reason": REASON}, format="json").status_code, 200)
        self.assertEqual(leads_status(), 200)
        self.assertEqual(PlatformOperationAudit.objects.filter(action="company.status", target_id=self.first.pk).count(), 2)

    def test_company_block_cannot_override_current_moderation_decision(self):
        from core.platform5.moderation_models import ModerationQueue

        with company_scope(self.second.pk):
            m.Company.objects.filter(pk=self.second.pk).update(status="suspended")
            ModerationQueue.objects.create(company=self.second, state="blocked")
        response = self.client_for(self.owner).patch(
            PREFIX_API + f"companies/{self.second.pk}/", {"status": "active", "reason": REASON}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertFalse(PlatformOperationAudit.objects.filter(action="company.status", target_id=self.second.pk).exists())

    def test_finance_can_read_one_assignment_with_reason_but_cannot_manage_plans(self):
        from core.platform5.plans_models import CompanyPlanAccess, PlanDefinition, PlanVersion

        definition = PlanDefinition.objects.create(code="synthetic-terms")
        version = PlanVersion.objects.create(plan=definition, version=3, label="Synthetic", state="published",
                                             price_minor=9000, currency="KGS", limits={"private": 1})
        now = timezone.now()
        with company_scope(self.first.pk):
            CompanyPlanAccess.objects.create(company=self.first, version=version, revision=2, active=True,
                                             starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=1))
        finance = self.client_for(self.finance)
        route = PREFIX_API + f"companies/{self.first.pk}/plan/"
        self.assertEqual(finance.post(route, {}, format="json").status_code, 400)
        projection = finance.post(route, {"reason": REASON}, format="json")
        self.assertEqual(projection.data["result"], {"assigned": True, "planCode": "synthetic-terms",
                                                     "planVersion": 3, "revision": 2, "active": True})
        self.assertEqual(finance.put(route, {"reason": REASON}, format="json").status_code, 405)
        self.assertEqual(finance.get(f"/api/v1/platform-management/plans/assignments/{self.first.pk}/").status_code, 403)
        self.assertEqual(self.client_for(self.support).post(route, {"reason": REASON}, format="json").status_code, 403)
        self.assertTrue(PlatformOperationAudit.objects.filter(actor=self.finance, action="company.plan_assignment.read",
                                                              target_id=self.first.pk, reason=REASON).exists())

    def test_postgresql_audit_rows_are_append_only(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL migration policy")
        event = PlatformOperationAudit.objects.create(actor=self.owner, action="fixture.insert",
                                                       target_type="system", target_id="-")
        with self.assertRaises(DatabaseError), transaction.atomic():
            PlatformOperationAudit.objects.filter(pk=event.pk).update(action="fixture.update")
        self.assertEqual(PlatformOperationAudit.objects.get(pk=event.pk).action, "fixture.insert")
        with self.assertRaises(DatabaseError), transaction.atomic():
            PlatformOperationAudit.objects.filter(pk=event.pk).delete()
