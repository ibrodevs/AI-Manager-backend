from contextlib import contextmanager
from io import StringIO
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .isolation import required_tenant_tables, runtime_database_issues, tenant_cache_key
from .middleware import set_tenant
from .tasks import deliver_outbox


class Stage2IsolationTests(TestCase):
    def setUp(self):
        self.local = m.Company.objects.create(name="Desk North")
        self.other = m.Company.objects.create(name="Desk South")
        self.owner = get_user_model().objects.create_user(
            username="desk-owner@example.test", email="desk-owner@example.test",
        )
        m.Membership.objects.create(company=self.local, user=self.owner, role="owner")
        self.client = APIClient()
        self.client.credentials(
            HTTP_AUTHORIZATION="Bearer " + issue_session(self.owner, True),
            HTTP_X_COMPANY_ID=str(self.local.pk),
        )

    def test_search_pagination_and_error_envelope(self):
        for name in ("Blue counter", "Blue storage", "Green counter"):
            m.Contact.objects.create(company=self.local, name=name)
        m.Contact.objects.create(company=self.other, name="Blue neighbor")
        url = "/api/v1/contacts/"
        page = self.client.get(url, {"search": "blue", "limit": 1})
        self.assertEqual(page.status_code, 200, page.data)
        self.assertEqual(page.data["count"], 2)
        self.assertEqual(len(page.data["results"]), 1)
        self.assertIn("offset=1", page.data["next"])
        second = self.client.get(url, {"search": "blue", "limit": 1, "offset": 1})
        self.assertNotEqual(page.data["results"][0]["id"], second.data["results"][0]["id"])
        invalid = self.client.get(url, {"limit": 101})
        self.assertEqual(invalid.status_code, 400)
        self.assertEqual(invalid.data["code"], "invalid")
        self.assertIn("limit", invalid.data["fields"])
        self.assertIsInstance(invalid.data["detail"], str)

    def test_legacy_branch_collection_is_read_only_and_excludes_archives(self):
        branch = m.Branch.objects.create(company=self.local, name="Old desk", archived_at=timezone.now())
        active = m.Branch.objects.create(company=self.local, name="New desk")
        url = "/api/v1/branches/"
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200, page.data)
        self.assertEqual([row["id"] for row in page.data["results"]], [str(active.pk)])
        closed = self.client.delete(f"{url}{branch.pk}/")
        self.assertEqual(closed.status_code, 405, closed.data)
        self.assertTrue(m.Branch.objects.filter(pk=branch.pk).exists())
        response = self.client.post("/api/v1/resources/", {"name": "Closed desk resource", "branchId": str(branch.pk)}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertIn("branch", response.data["fields"])

    def test_polling_and_cache_are_partitioned_by_company(self):
        m.Notification.objects.create(company=self.local, title="Desk schedule")
        m.Notification.objects.create(company=self.other, title="Storage schedule")
        url = "/api/v1/events/"
        snapshot = self.client.get(url, {"after": 0})
        self.assertEqual(snapshot.status_code, 200, snapshot.data)
        notices = [item["notification"]["title"] for item in snapshot.data["events"]
                   if item["type"] == "notification"]
        self.assertEqual(notices, ["Desk schedule"])
        cache.set(tenant_cache_key(self.local.pk, "notice-badge"), 1, timeout=10)
        self.assertIsNone(cache.get(tenant_cache_key(self.other.pk, "notice-badge")))
        cache.delete(tenant_cache_key(self.local.pk, "notice-badge"))

    @override_settings(ALLOW_OUTBOUND_EMAIL=True, EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_archived_jobs_remain_intact_and_fake_backend_is_not_delivery(self):
        m.Company.objects.filter(pk=self.other.pk).update(
            status="closed", archived_at=timezone.now()
        )
        a = m.Outbox.objects.create(company=self.local, kind="email", idempotency_key="local-desk-alert")
        b = m.Outbox.objects.create(company=self.other, kind="email", idempotency_key="archived-desk-alert")
        with patch("django.core.mail.EmailMessage.send") as send:
            deliver_outbox()
        send.assert_not_called()
        a.refresh_from_db()
        b.refresh_from_db()
        self.assertEqual(a.status, "unconfigured")
        self.assertEqual(b.status, "pending")


    @override_settings(
        ALLOW_OUTBOUND_EMAIL=True,
        EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend",
        EMAIL_HOST="sender.example.test",
    )
    def test_smtp_rejection_does_not_claim_delivery(self):
        job = m.Outbox.objects.create(
            company=self.local, kind="email", idempotency_key="desk-smtp-unaccepted",
            payload={"subject": "Fixture", "body": "Fixture", "to": "receiver@example.test"},
        )
        with patch("django.core.mail.EmailMessage.send", return_value=0) as send:
            deliver_outbox()
        send.assert_called_once_with(fail_silently=False)
        job.refresh_from_db()
        self.assertEqual((job.status, job.attempts, job.last_error), ("retry", 1, "delivery_failed"))


@skipUnless(connection.vendor == "postgresql", "PostgreSQL non-owner runtime")
class RestrictedStage2RoleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        with connection.cursor() as c:
            c.execute("""
                DO $$ BEGIN
                  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='allmanager_stage2_rls_test')
                  THEN CREATE ROLE allmanager_stage2_rls_test NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE;
                  END IF;
                END $$
            """)
            c.execute("GRANT USAGE ON SCHEMA public TO allmanager_stage2_rls_test")
            c.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO allmanager_stage2_rls_test")
            c.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO allmanager_stage2_rls_test")
        cls.a = m.Company.objects.create(name="Design tenant")
        cls.b = m.Company.objects.create(name="Build tenant")
        cls.org_a = m.Organization.objects.create(company=cls.a, name="Design directory")
        m.Organization.objects.create(company=cls.b, name="Build directory")
        cls.logo_a = m.CompanyLogo.objects.create(company=cls.a, content=b"synthetic local")
        m.CompanyLogo.objects.create(company=cls.b, content=b"synthetic neighbor")
        owner = get_user_model().objects.create_user(username="design@example.test", email="design@example.test")
        m.Membership.objects.create(company=cls.a, user=owner, role="owner")
        m.Contact.objects.create(company=cls.a, name="Design desk")
        m.Contact.objects.create(company=cls.b, name="Build desk")
        cls.token = issue_session(owner, True)

    @contextmanager
    def ordinary_runtime_role(self):
        with transaction.atomic():
            with connection.cursor() as c:
                c.execute("SET LOCAL ROLE allmanager_stage2_rls_test")
            try:
                yield
            finally:
                with connection.cursor() as c:
                    c.execute("RESET ROLE")

    def test_checks_runtime_role_and_new_tables_then_reads_real_api(self):
        with self.assertRaises(CommandError):
            call_command("check_runtime_db", stdout=StringIO())
        with self.ordinary_runtime_role():
            self.assertEqual(runtime_database_issues(), [])
            self.assertIn("core_companylogo", required_tenant_tables())
            self.assertIn("core_ownershiptransfer", required_tenant_tables())
            self.assertIn("core_organization", required_tenant_tables())
            out = StringIO()
            call_command("check_runtime_db", stdout=out)
            self.assertIn("FORCE RLS active", out.getvalue())
            with override_settings(REQUIRE_RESTRICTED_RUNTIME_DB=True):
                self.assertEqual(self.client.get("/ready/").json()["checks"]["tenantDatabase"], "ok")

            set_tenant(self.a.pk)
            self.assertEqual(list(m.CompanyLogo.objects.values_list("pk", flat=True)), [self.logo_a.pk])
            self.assertEqual(m.OwnershipTransfer.objects.count(), 0)
            self.assertEqual(list(m.Organization.objects.values_list("pk", flat=True)), [self.org_a.pk])

            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION="Bearer " + self.token)
            result = client.get("/api/v1/contacts/", {"search": "desk"})
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual([row["name"] for row in result.data["results"]], ["Design desk"])
            unavailable = client.get("/api/v1/contacts/", HTTP_X_COMPANY_ID=str(self.b.pk))
            self.assertEqual(unavailable.status_code, 404)
            self.assertEqual(unavailable.data["code"], "not_found")
            repeated = client.get("/api/v1/contacts/")
            self.assertEqual([row["name"] for row in repeated.data["results"]], ["Design desk"])
