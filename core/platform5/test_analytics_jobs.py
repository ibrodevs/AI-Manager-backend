"""Synthetic background exports. Exercise only local roles and approved product flows."""
import csv
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Event
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from core import models as m
from core.auth import issue_session
from core.communications.delivery import process_next
from core.communications.delivery_worker import tick
from core.communications.models_delivery import DeliveryJob
from . import analytics_jobs as jobs
from .analytics_exports import csv_bytes
from .analytics_fixture import DAY, seed_analytics
from .analytics_models import AnalyticsReportJob as Report
from .test_analytics import PATH, parse_xlsx

COLLECTION = PATH + "exports/"


def document(key):
    return COLLECTION + key + "/file/"


def parameters(kind="csv"):
    return {"fileType": kind, "requestId": str(uuid4()), "from": DAY, "to": DAY}


def session(company, user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(user, True), HTTP_X_COMPANY_ID=str(company.pk))
    return client


class PrivateDatabaseTest(TestCase):
    def test_unprotected_storage_refuses_background_without_breaking_old_export(self):
        company = m.Company.objects.create(name="Synthetic")
        admin = get_user_model().objects.create_user("tester@example.invalid")
        m.Membership.objects.create(company=company, user=admin, role="admin")
        desk = session(company, admin)
        self.assertEqual(desk.post(COLLECTION, parameters(), format="json").status_code, 503)
        self.assertEqual(desk.get(PATH + "export/", {"fileType": "csv"}).status_code, 200)
        self.assertFalse(Report.objects.exists())


class Fixtures:
    def setUp(self):
        self.company = m.Company.objects.create(name="Synthetic analytics", timezone="Asia/Bishkek", status="active")
        self.admin = get_user_model().objects.create_user("admin@example.invalid", first_name="Sample operator")
        self.member = m.Membership.objects.create(company=self.company, user=self.admin, role="admin")
        self.desk = session(self.company, self.admin)
        with connection.cursor() as cursor:
            cursor.execute("""
                DO $$ BEGIN
                  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='allmanager_reports_test') THEN
                    CREATE ROLE allmanager_reports_test NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE;
                  END IF;
                END $$
            """)
            cursor.execute("GRANT USAGE ON SCHEMA public TO allmanager_reports_test")
            cursor.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO allmanager_reports_test")
            cursor.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO allmanager_reports_test")

    def call(self, method, path=COLLECTION, data=None, client=None):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE allmanager_reports_test")
            try:
                action = getattr(client or self.desk, method)
                resp = action(path, data, format="json") if data is not None else action(path)
            finally:
                cursor.execute("RESET ROLE")
        self.assertEqual(resp.headers["Cache-Control"], "private, no-store")
        return resp

    def create(self, params=None, client=None):
        result = self.call("post", data=params or parameters(), client=client)
        self.assertEqual(result.status_code, 202, result.data)
        return result.data["id"]

    def run_worker(self):
        self.assertEqual(tick(self.company.pk, budget=100)["failed"], 0)

    def task(self, key):
        return DeliveryJob.objects.get(company=self.company, kind=jobs.KIND, payload__reportId=key)


@skipUnless(connection.vendor == "postgresql", "The asynchronous artifact requires FORCE RLS")
@override_settings(COMMUNICATIONS_OUTBOUND_ENABLED=False)
class ReportJobTests(Fixtures, TestCase):
    def test_both_file_types_match_synchronous_export_and_are_never_public(self):
        operator = get_user_model().objects.create_user("operator@example.invalid", first_name="North operator")
        employee = m.Membership.objects.create(company=self.company, user=operator, role="staff")
        fixture = seed_analytics(self.company, operator)
        for kind in ("csv", "xlsx"):
            with self.subTest(kind=kind):
                query = {**parameters(kind), "branch": str(fixture["north"].pk), "employee": str(employee.pk)}
                sync = self.call("get", PATH + "export/", {k: v for k, v in query.items() if k != "requestId"})
                self.assertEqual(sync.status_code, 200)
                with patch.object(jobs, "report") as builder:
                    key = self.create(query)
                    self.assertEqual(self.create(query), key)
                    self.assertEqual(self.call("get", document(key)).status_code, 409)
                    builder.assert_not_called()
                self.assertEqual(self.task(key).payload, {"reportId": key})
                self.assertEqual(self.call("get", COLLECTION + key + "/").data["status"], "queued")
                self.run_worker()
                item = self.call("get", COLLECTION + key + "/").data
                self.assertEqual(set(item), {"id", "status", "filters", "timezone", "size", "fileType",
                                            "createdAt", "completedAt", "expiresAt"})
                self.assertEqual((item["fileType"], item["status"]), (kind, "ready"))
                self.assertEqual(self.task(key).status, "saved")
                self.assertEqual(self.create(query), key)
                download = self.call("get", document(key))
                self.assertEqual(download.status_code, 200)
                self.assertIn("attachment", download.headers["Content-Disposition"])
                self.assertEqual(download.headers["Content-Type"], sync.headers["Content-Type"])
                self.assertEqual(download.headers["X-Content-Type-Options"], "nosniff")
                self.assertEqual(len(download.content), item["size"])
                if kind == "csv":
                    self.assertEqual(download.content, sync.content)
                else:
                    self.assertEqual(parse_xlsx(download.content), parse_xlsx(sync.content))
                self.assertNotIn(download.content[:15], bytes(Report.objects.get(pk=key).sealed_result))
        self.assertEqual(Report.objects.count(), 2)
        self.assertEqual(len(self.call("get").data["items"]), 2)
        self.assertEqual(m.Audit.objects.filter(action="analytics.export.download").count(), 2)
        self.assertNotIn("North operator", str(list(m.Audit.objects.filter(
            action__startswith="analytics.export.").values("before", "after"))))

    def test_filters_frozen_before_worker_and_changed_replay_conflicts(self):
        inputs = {"fileType": "csv", "requestId": str(uuid4())}
        key = self.create(inputs)
        first = self.call("get", COLLECTION + key + "/").data
        self.company.timezone = "UTC"
        self.company.save(update_fields=["timezone"])
        self.assertEqual(self.create(inputs), key)
        self.assertEqual(self.call("post", data={**inputs, "fileType": "xlsx"}).status_code, 409)
        self.assertEqual(self.call("post", data={**inputs, "to": DAY}).status_code, 409)
        self.run_worker()
        rows = list(csv.reader(StringIO(self.call("get", document(key)).content.decode("utf-8-sig"))))
        self.assertEqual([rows[i][2] for i in (1, 2, 3)], [first["filters"]["from"], first["filters"]["to"], "Asia/Bishkek"])
        self.assertEqual(Report.objects.count(), 1)
        self.assertEqual(DeliveryJob.objects.filter(kind=jobs.KIND).count(), 1)

    def test_invalid_period_unknown_member_and_global_limits_do_not_create_new_tasks(self):
        for changes, status in (({"to": "2028-05-19"}, 400), ({"branch": str(uuid4())}, 404),
                                ({"employee": str(uuid4())}, 404), ({"fileType": "other"}, 400)):
            self.assertEqual(self.call("post", data={**parameters(), **changes}).status_code, status)
        for _ in range(jobs.MAX_PERSONAL):
            self.create()
        self.assertEqual(self.call("post", data=parameters()).status_code, 409)
        self.assertEqual(Report.objects.count(), jobs.MAX_PERSONAL)

    def test_author_membership_and_current_session_are_all_required(self):
        owner = get_user_model().objects.create_user("owner@example.invalid")
        m.Membership.objects.create(company=self.company, user=owner, role="owner")
        colleague = session(self.company, owner)
        neighbor = m.Company.objects.create(name="Independent sample")
        m.Membership.objects.create(company=neighbor, user=self.admin, role="admin")
        other = session(neighbor, self.admin)
        key = self.create()
        self.run_worker()
        for client in (other, colleague):
            self.assertEqual(self.call("get", client=client).data["items"], [])
            self.assertEqual(self.call("get", document(key), client=client).status_code, 404)
            self.assertEqual(self.call("get", COLLECTION + key + "/", client=client).status_code, 404)
            self.assertEqual(self.call("delete", COLLECTION + key + "/", client=client).status_code, 404)
        self.create(client=colleague)
        m.AccessSession.objects.filter(user=self.admin).update(revoked_at=timezone.now())
        self.assertEqual(self.call("get", document(key)).status_code, 401)
        self.desk = session(self.company, self.admin)
        self.assertEqual(self.call("get", document(key)).status_code, 200)
        self.member.role = "staff"
        self.member.save(update_fields=["role"])
        self.assertEqual(self.call("get", document(key)).status_code, 403)
        self.assertEqual(self.call("post", data=parameters()).status_code, 403)
        self.member.role = "admin"
        self.member.branch_ids = [str(uuid4())]
        self.member.save(update_fields=["role", "branch_ids"])
        self.assertEqual(self.call("get", document(key)).status_code, 403)
        self.assertEqual(self.call("post", data=parameters()).status_code, 403)

    def test_recheck_author_after_claim_and_before_storing_any_result(self):
        key = self.create()

        def render(data):
            self.member.permissions = {}
            self.member.service_ids = [str(uuid4())]
            self.member.save(update_fields=["service_ids"])
            return csv_bytes(data)

        with patch.object(jobs, "csv_bytes", side_effect=render):
            self.run_worker()
        row = Report.objects.get(pk=key)
        self.assertEqual((row.status, row.size, row.sealed_result), ("cancelled", 0, None))
        self.assertEqual(self.task(key).status, "suppressed")

    def test_no_work_if_access_revoked_while_waiting(self):
        key = self.create()
        self.member.disabled_at = timezone.now()
        self.member.save(update_fields=["disabled_at"])
        with patch.object(jobs, "report") as builder:
            self.run_worker()
            builder.assert_not_called()
        row = Report.objects.get(pk=key)
        self.assertEqual((row.status, row.sealed_result), ("cancelled", None))

    def test_time_limit_size_and_known_errors_never_publish_a_file(self):
        for field in ("MAX_RESULT", "BUILD_SECONDS"):
            key = self.create()
            with patch.object(jobs, field, 0):
                self.run_worker()
            row = Report.objects.get(pk=key)
            self.assertEqual((row.status, row.size, row.sealed_result), ("failed", 0, None))
            self.assertEqual(self.task(key).status, "dead")
            self.assertEqual(self.call("get", document(key)).status_code, 409)

    def test_expiry_is_logical_even_before_cleanup_and_physical_on_next_tick(self):
        key = self.create()
        self.run_worker()
        waiting = self.create()
        Report.objects.filter(company=self.company).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.call("get", document(key)).status_code, 410)
        self.assertEqual(self.call("get", COLLECTION + key + "/").data["size"], 0)
        self.assertEqual(self.call("get", COLLECTION + waiting + "/").data["status"], "expired")
        self.run_worker()
        self.assertEqual(Report.objects.filter(status="expired", sealed_result=None, size=0).count(), 2)
        self.assertEqual(self.task(waiting).status, "suppressed")

    def test_cancel_and_company_archive_clear_artifacts_and_only_cancel_own_work(self):
        key = self.create()
        other = self.create()
        self.run_worker()
        self.assertEqual(self.call("delete", COLLECTION + key + "/").status_code, 204)
        self.assertEqual(self.call("delete", COLLECTION + key + "/").status_code, 204)
        self.assertEqual(self.call("get", document(key)).status_code, 410)
        self.assertEqual(self.call("get", document(other)).status_code, 200)
        self.company.status = "closed"
        self.company.archived_at = timezone.now()
        self.company.save()
        self.assertEqual(tick()["failed"], 0)
        self.assertEqual(Report.objects.filter(status="cancelled", sealed_result=None, size=0).count(), 2)

    def test_interrupted_local_attempt_does_not_duplicate_the_report(self):
        key = self.create()
        DeliveryJob.objects.filter(pk=self.task(key).pk).update(
            status="processing", attempts=1, lease_until=timezone.now() - timedelta(seconds=2))
        self.run_worker()
        self.assertEqual(self.task(key).attempts, 2)
        self.assertEqual(self.task(key).status, "saved")
        self.assertEqual(m.Audit.objects.filter(action="analytics.export.ready").count(), 1)


@skipUnless(connection.vendor == "postgresql", "Concurrent test needs independent PostgreSQL connections")
class ConcurrentCancellation(Fixtures, TransactionTestCase):
    def test_cancel_during_render_cannot_rehydrate_a_result(self):
        key = self.create()
        building, released = Event(), Event()

        def pause(data):
            building.set()
            if not released.wait(timeout=10):
                raise TimeoutError()
            return csv_bytes(data)

        def work():
            try:
                return process_next(self.company.pk)
            finally:
                connections.close_all()

        with patch.object(jobs, "csv_bytes", side_effect=pause), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(work)
            try:
                self.assertTrue(building.wait(timeout=5))
                self.assertEqual(self.call("delete", COLLECTION + key + "/").status_code, 204)
            finally:
                released.set()
            self.assertTrue(future.result(timeout=5))
        row = Report.objects.get(pk=key)
        self.assertEqual((row.status, row.sealed_result, row.size), ("cancelled", None, 0))
        self.assertEqual(self.task(key).status, "suppressed")
