"""Disposable synthetic CSV imports only, no outbound delivery."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from threading import Event
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import business_service_import as jobs, models as m
from .auth import issue_session
from .business_knowledge_models import ServiceImportJob as Job
from .communications.delivery import process_next
from .communications.delivery_worker import tick
from .communications.models_delivery import DeliveryJob

BASE = "/api/v1/business/knowledge/services/imports/"
PREVIEW = BASE + "preview/"
SOURCE = "Цена;Длительность;Услуга;Прочее\n12,50;30;Первая услуга;не импортировать\n25;;Вторая услуга;пример\n".encode()


def table(data=SOURCE, *, name="synthetic.csv", **fields):
    return {"file": SimpleUploadedFile(name, data), "requestId": str(uuid4()), "name": 2,
            "price": 0, "duration": 1, **fields}


def actor(company, name="admin", role="admin"):
    user = get_user_model().objects.create_user(f"{name}@example.invalid")
    member = m.Membership.objects.create(company=company, user=user, role=role, permissions={"edit_questionnaire": True})
    return member, session(company, user)


def session(company, user):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(user, True), HTTP_X_COMPANY_ID=str(company.pk))
    return client


class ImportGuard(TestCase):
    def test_unprotected_connection_refuses_new_jobs_without_changing_legacy_contract(self):
        company = m.Company.objects.create(name="Test")
        _, desk = actor(company, role="owner")
        self.assertEqual(desk.post(PREVIEW, table()).status_code, 503)
        old = table()
        del old["requestId"]
        legacy = desk.post("/api/v1/business/knowledge/services/import/", old)
        self.assertEqual((legacy.status_code, legacy.data["count"], len(legacy.data["ids"])), (201, 2, 2))
        self.assertFalse(Job.objects.exists())


@contextmanager
def restricted():
    # No outer transaction: worker preparation must not pin the claim lock.
    with connection.cursor() as cursor:
        cursor.execute("SET ROLE allmanager_import_test")
        try:
            yield
        finally:
            cursor.execute("RESET ROLE")


class Fixtures:
    def setUp(self):
        self.company = m.Company.objects.create(name="Synthetic", currency="KGS", status="active")
        self.member, self.desk = actor(self.company)
        with connection.cursor() as cursor:
            cursor.execute("""
                DO $$ BEGIN
                  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='allmanager_import_test') THEN
                    CREATE ROLE allmanager_import_test NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE;
                  END IF;
                END $$
            """)
            cursor.execute("GRANT USAGE ON SCHEMA public TO allmanager_import_test")
            cursor.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO allmanager_import_test")
            cursor.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO allmanager_import_test")

    def call(self, method, path=BASE, body=None, client=None):
        with restricted():
            action = getattr(client or self.desk, method)
            response = action(path, body, format="multipart") if body else action(path)
        self.assertEqual(response.headers["Cache-Control"], "private, no-store")
        return response

    def preview(self, data=SOURCE, client=None, **fields):
        attrs = table(data, **fields)
        response = self.call("post", PREVIEW, attrs, client)
        self.assertEqual(response.status_code, 200, response.data.get("code"))
        return {"requestId": attrs["requestId"], "previewToken": response.data["previewToken"], "confirm": "true"}

    def start(self, params=None, data=SOURCE, client=None):
        reply = self.call("post", BASE, table(data, **(params or self.preview(data, client))), client)
        self.assertEqual(reply.status_code, 202, reply.data)
        return reply.data["id"]

    def work(self):
        with restricted():
            self.assertEqual(tick(self.company.pk, budget=100)["failed"], 0)

    def task(self, key):
        return DeliveryJob.objects.get(company=self.company, kind=jobs.KIND, payload__importId=key)


@skipUnless(connection.vendor == "postgresql", "Private staging requires PostgreSQL FORCE RLS")
@override_settings(COMMUNICATIONS_OUTBOUND_ENABLED=False)
class ServiceImportTests(Fixtures, TestCase):
    def test_preview_is_pure_mapped_confirmation_is_explicit_and_replay_does_not_reinsert(self):
        attrs = table()
        preview = self.call("post", PREVIEW, attrs)
        self.assertEqual(preview.status_code, 200, preview.data.get("code"))
        self.assertEqual(preview.data["items"], [
            {"row": 2, "name": "Первая услуга", "priceMin": 1250, "durationMin": 30},
            {"row": 3, "name": "Вторая услуга", "priceMin": 2500, "durationMin": None},
        ])
        self.assertEqual((preview.data["currency"], preview.data["count"]), ("KGS", 2))
        self.assertNotIn("не импортировать", str(preview.data))
        self.assertNotIn("synthetic.csv", str(preview.data))
        initial = {"requestId": attrs["requestId"], "previewToken": preview.data["previewToken"]}
        for changes in ({}, {"confirm": "false"}):
            self.assertEqual(self.call("post", BASE, table(**initial, **changes)).status_code, 400)
        for model in (m.Service, Job, m.Audit, DeliveryJob, m.Questionnaire):
            self.assertFalse(model.objects.exists(), model)
        confirmed = {**initial, "confirm": "true"}
        with patch.object(jobs, "parse") as parse:
            key = self.start(confirmed)
            self.assertEqual(self.start(confirmed), key)
            parse.assert_not_called()
        self.assertEqual(self.task(key).payload, {"importId": key})
        self.assertFalse(m.Service.objects.exists())
        self.assertNotIn("Первая услуга".encode(), bytes(Job.objects.get(pk=key).pending_file))
        waiting = self.call("get", BASE + key + "/").data
        self.assertEqual(set(waiting), {"id", "status", "currency", "count", "createdCount", "errorCode",
                                        "createdAt", "expiresAt", "completedAt"})
        self.assertEqual((waiting["status"], waiting["createdCount"]), ("queued", 0))
        self.work()
        self.assertEqual(self.task(key).status, "saved")
        self.assertEqual(self.start(confirmed), key)
        self.assertEqual(self.call("get").data["items"][0]["createdCount"], 2)
        self.assertEqual(self.call("delete", BASE + key + "/").status_code, 409)
        self.assertEqual(list(m.Service.objects.order_by("price_min").values_list(
            "name", "price_type", "price_min", "duration_min", "currency")),
            [("Первая услуга", "exact", 1250, 30, "KGS"), ("Вторая услуга", "exact", 2500, None, "KGS")])
        self.assertFalse(m.Questionnaire.objects.exists())
        self.assertEqual(Job.objects.filter(status="ready", pending_file=None).count(), 1)
        self.assertEqual(m.Audit.objects.filter(action="kb.service.import").count(), 1)
        self.assertNotIn("Первая услуга", str(list(m.Audit.objects.values("before", "after"))))
        self.assertEqual(DeliveryJob.objects.filter(kind=jobs.KIND).count(), 1)

    def test_invalid_rows_and_ambiguous_mapping_fail_before_queue(self):
        for attrs, code in [
            (table(name="synthetic.xlsx"), "unsupported_file"),
            (table(price=2), "invalid_mapping"),
            (table(duration=5), "invalid_mapping"),
            (table(SOURCE + "20;10; первая  УСЛУГА ;пример\n".encode()), "duplicate_row"),
            (table(SOURCE + b"12.345;20;Third;data\n"), "invalid_row"),
            (table(SOURCE + b"10;1441;Third;data\n"), "invalid_row"),
            (table(SOURCE + b"12;20;Third\n"), "invalid_row"),
            (table(SOURCE + b"100000001;20;Third;data\n"), "invalid_row"),
            (table(SOURCE + b"1;0;Third;data\n"), "invalid_row"),
            (table(SOURCE + b"1;3;Third;" + b"a"*2001), "invalid_csv"),
        ]:
            with self.subTest(code=code):
                reply = self.call("post", PREVIEW, attrs)
                self.assertEqual((reply.status_code, reply.data["code"]), (400, code))
        self.assertFalse(m.Service.objects.exists())
        self.assertFalse(Job.objects.exists())
        self.assertFalse(DeliveryJob.objects.exists())

    def test_limit_is_300_data_rows_plus_header(self):
        raw = b"Price,Duration,Name\n" + b"".join(f"{n},30,Test service {n}\n".encode() for n in range(300))
        self.assertEqual(self.call("post", PREVIEW, table(raw + b"12,60,Extra\n")).status_code, 400)
        key = self.start(data=raw)
        self.work()
        self.assertEqual(m.Service.objects.count(), 300)
        self.assertEqual(Job.objects.get(pk=key).status, "ready")

    def test_confirmation_binds_author_tenant_file_mapping_operation_currency_and_time(self):
        confirm = self.preview()
        _, owner = actor(self.company, "owner", "owner")
        neighbor = m.Company.objects.create(name="Independent synthetic company")
        m.Membership.objects.create(company=neighbor, user=self.member.user, role="owner")
        other = session(neighbor, self.member.user)
        for client in (owner, other):
            result = self.call("post", BASE, table(**confirm), client)
            self.assertEqual(result.status_code, 409)
        for changes in ({"price": 1, "duration": 0}, {"requestId": str(uuid4())}):
            self.assertEqual(self.call("post", BASE, table(**{**confirm, **changes})).status_code, 409)
        self.assertEqual(self.call("post", BASE, table(SOURCE.replace(b"25;", b"35;"), **confirm)).status_code, 409)
        future = timezone.now() + timedelta(minutes=16)
        with patch.object(jobs.timezone, "now", return_value=future):
            response = self.call("post", BASE, table(**confirm))
            self.assertEqual((response.status_code, response.data["code"]), (410, "service_preview_expired"))
        self.assertFalse(Job.objects.exists())
        key = self.start(confirm)
        for client in (owner, other):
            self.assertEqual(self.call("get", client=client).data["items"], [])
            self.assertEqual(self.call("get", BASE + key + "/", client=client).status_code, 404)
            self.assertEqual(self.call("delete", BASE + key + "/", client=client).status_code, 404)
        other_data = SOURCE.replace(b"25;", b"45;")
        altered = self.preview(other_data, requestId=confirm["requestId"])
        self.assertEqual(self.call("post", BASE, table(other_data, **altered)).status_code, 409)
        another = self.preview()
        self.company.currency = "KZT"
        self.company.save(update_fields=["currency"])
        self.assertEqual(self.call("post", BASE, table(**another)).status_code, 409)
        self.work()
        self.assertEqual(Job.objects.get(pk=key).error_code, "currency_changed")
        self.assertFalse(m.Service.objects.exists())

    def test_duplicate_or_change_after_queue_never_overwrites_catalogue(self):
        key = self.start()
        original = m.Service.objects.create(
            company=self.company, name="ВТОРАЯ  УСЛУГА", price_type="exact", price_min=9999, active=False)
        conflict = self.call("post", PREVIEW, table())
        self.assertEqual((conflict.status_code, conflict.data["code"]), (409, "duplicate_name"))
        with patch.object(jobs, "MAX_CATALOGUE_SCAN", 0):
            self.assertEqual(self.call("post", PREVIEW, table()).data["code"], "catalogue_limit")
        self.work()
        row = Job.objects.get(pk=key)
        self.assertEqual((row.status, row.error_code, row.pending_file), ("failed", "duplicate_name", None))
        self.assertEqual(self.task(key).status, "dead")
        self.assertEqual(list(m.Service.objects.values_list("pk", "price_min", "active")), [(original.pk, 9999, False)])
        self.assertFalse(m.Audit.objects.filter(action="kb.service.import").exists())

    def test_two_distinct_confirmations_competing_for_same_name_import_once(self):
        first, second = self.start(), self.start()
        self.work()
        self.assertEqual(Job.objects.get(pk=first).status, "ready")
        self.assertEqual(Job.objects.get(pk=second).error_code, "duplicate_name")
        self.assertEqual(m.Service.objects.count(), 2)
        self.assertEqual(m.Audit.objects.filter(action="kb.service.import").count(), 1)

    def test_unavailable_privilege_and_access_revocation_during_queue(self):
        confirm = self.preview()
        member = self.member
        for role, can_edit, branch_ids, service_ids in (
            ("staff", True, [], []), ("admin", False, [], []),
            ("admin", True, [str(uuid4())], []), ("admin", True, [], [str(uuid4())]),
        ):
            member.role, member.permissions = role, {"edit_questionnaire": can_edit}
            member.branch_ids, member.service_ids = branch_ids, service_ids
            member.save()
            self.assertEqual(self.call("post", PREVIEW, table()).status_code, 403)
            self.assertEqual(self.call("post", BASE, table(**confirm)).status_code, 403)
        self.assertFalse(Job.objects.exists())
        member.service_ids = []
        member.save()
        key = self.start(confirm)
        member.disabled_at = timezone.now()
        member.save(update_fields=["disabled_at"])
        with patch.object(jobs, "parse") as parse:
            self.work()
            parse.assert_not_called()
        row = Job.objects.get(pk=key)
        self.assertEqual((row.status, row.error_code, row.pending_file), ("cancelled", "access_changed", None))
        self.assertEqual(self.task(key).status, "suppressed")
        self.assertFalse(m.Service.objects.exists())

    def test_pending_ceiling_expiry_cancel_and_inactive_cleanup(self):
        keys = [self.start() for _ in range(jobs.MAX_PENDING)]
        refused = self.call("post", BASE, table(**self.preview()))
        self.assertEqual((refused.status_code, refused.data["code"]), (409, "import_limit"))
        key, cancelled = keys[:2]
        Job.objects.filter(pk=key).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.call("get", BASE + key + "/").data["status"], "expired")
        for _ in range(2):
            self.assertEqual(self.call("delete", BASE + cancelled + "/").status_code, 204)
        with restricted():
            self.assertEqual(tick(self.company.pk, budget=0)["failed"], 0)
        self.assertEqual(Job.objects.filter(status="expired", pending_file=None).count(), 1)
        self.assertEqual(Job.objects.filter(status="cancelled", pending_file=None).count(), 1)
        self.company.archived_at = timezone.now()
        self.company.save(update_fields=["archived_at"])
        with restricted():
            self.assertEqual(tick(self.company.pk)["failed"], 0)
        self.assertFalse(Job.objects.exclude(pending_file=None).exists())
        self.assertEqual(DeliveryJob.objects.filter(kind=jobs.KIND, status="suppressed").count(), len(keys))
        self.assertFalse(m.Service.objects.exists())

    def test_late_database_constraint_rolls_back_earlier_batch(self):
        key = self.start()
        original = m.Service.objects.bulk_create

        def late_failure(records, **kwargs):
            original(records[:1])
            raise IntegrityError("Synthetic late insert failure")

        with patch.object(m.Service.objects, "bulk_create", side_effect=late_failure):
            self.work()
        self.assertFalse(m.Service.objects.exists())
        row = Job.objects.get(pk=key)
        self.assertEqual((row.status, row.error_code, row.pending_file), ("failed", "catalogue_conflict", None))
        self.assertFalse(m.Audit.objects.filter(action="kb.service.import").exists())

    def test_import_deadline_during_insert_rolls_back_even_the_last_batch(self):
        key = self.start()
        bulk_insert = m.Service.objects.bulk_create
        clock = timezone.now
        current = clock()

        def insert(*args, **kwargs):
            nonlocal current
            bulk_insert(*args, **kwargs)
            current = clock() + timedelta(minutes=16)

        with patch.object(jobs.timezone, "now", side_effect=lambda: current), \
                patch.object(m.Service.objects, "bulk_create", side_effect=insert):
            self.work()
        self.assertFalse(m.Service.objects.exists())
        self.assertEqual(Job.objects.get(pk=key).status, "expired")
        self.assertFalse(m.Audit.objects.filter(action="kb.service.import").exists())

    def test_owner_can_omit_duration_but_must_reauthenticate_after_revocation(self):
        member, desk = actor(self.company, "catalogue-owner", "owner")
        raw = b"Service,Price\nSample A,1.25\n"
        values = {"file": SimpleUploadedFile("source.csv", raw), "name": 0, "price": 1, "requestId": str(uuid4())}
        response = self.call("post", PREVIEW, values, desk)
        self.assertEqual(response.status_code, 200, response.data.get("code"))
        self.assertIsNone(response.data["items"][0]["durationMin"])
        values.update(confirm="true", previewToken=response.data["previewToken"])
        m.AccessSession.objects.filter(user=member.user).update(revoked_at=timezone.now())
        values["file"] = SimpleUploadedFile("source.csv", raw)
        self.assertEqual(self.call("post", BASE, values, desk).status_code, 401)
        self.assertFalse(Job.objects.exists())
        desk = session(self.company, member.user)
        values["file"] = SimpleUploadedFile("source.csv", raw)
        self.assertEqual(self.call("post", BASE, values, desk).status_code, 202)
        self.work()
        self.assertEqual(m.Service.objects.get().price_min, 125)

    def test_version_change_requires_fresh_preview_and_lease_retry_commits_once(self):
        key = self.start()
        with patch.object(jobs, "VERSION", "csv-v2"):
            self.work()
        self.assertEqual(Job.objects.get(pk=key).error_code, "preview_invalid")
        self.assertFalse(m.Service.objects.exists())
        key = self.start()
        DeliveryJob.objects.filter(pk=self.task(key).pk).update(
            status="processing", attempts=1, lease_until=timezone.now()-timedelta(seconds=1))
        self.work()
        self.work()
        self.assertEqual((self.task(key).attempts, self.task(key).status), (2, "saved"))
        self.assertEqual(m.Service.objects.count(), 2)
        self.assertEqual(m.Audit.objects.filter(action="kb.service.import").count(), 1)


@skipUnless(connection.vendor == "postgresql", "Requires independent PostgreSQL transactions")
@override_settings(COMMUNICATIONS_OUTBOUND_ENABLED=False)
class ServiceImportRaces(Fixtures, TransactionTestCase):
    def worker(self):
        try:
            with restricted():
                return process_next(self.company.pk)
        finally:
            connections.close_all()

    def test_delete_during_local_parse_does_not_restore_cancelled_import(self):
        key = self.start()
        started, release = Event(), Event()
        original = jobs.parse

        def pause(*args):
            started.set()
            if not release.wait(timeout=10):
                raise TimeoutError()
            return original(*args)

        with patch.object(jobs, "parse", side_effect=pause), ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(self.worker)
            try:
                self.assertTrue(started.wait(timeout=5))
                self.assertEqual(self.call("delete", BASE + key + "/").status_code, 204)
            finally:
                release.set()
            self.assertTrue(worker.result(timeout=5))
        self.assertFalse(m.Service.objects.exists())
        self.assertEqual(self.task(key).status, "suppressed")
        self.assertEqual(Job.objects.get(pk=key).status, "cancelled")

    def test_membership_is_revalidated_after_parse_before_any_write(self):
        key = self.start()
        started, release = Event(), Event()
        original = jobs.parse

        def pause(*args):
            data = original(*args)
            started.set()
            if not release.wait(timeout=10):
                raise TimeoutError()
            return data

        with patch.object(jobs, "parse", side_effect=pause), ThreadPoolExecutor(max_workers=1) as pool:
            worker = pool.submit(self.worker)
            try:
                self.assertTrue(started.wait(timeout=5))
                self.member.permissions = {}
                self.member.save(update_fields=["permissions"])
            finally:
                release.set()
            self.assertTrue(worker.result(timeout=5))
        self.assertFalse(m.Service.objects.exists())
        self.assertEqual(Job.objects.get(pk=key).error_code, "access_changed")

    def test_regular_create_and_patch_hold_same_catalogue_lock_as_import(self):
        from django.db import OperationalError, transaction

        _, editor = actor(self.company, "editor")
        original_save = m.Service.save
        for method in ("post", "patch"):
            with self.subTest(method=method):
                path = "/api/v1/services/"
                data = SOURCE.replace("Вторая услуга".encode(), f"Test {method}".encode())
                key = self.start(data=data)
                if method == "patch":
                    manual = m.Service.objects.create(
                        company=self.company, name="Initial", price_type="exact", price_min=777)
                    path += str(manual.pk) + "/"
                started, release = Event(), Event()

                def pause(instance, *args, **kwargs):
                    started.set()
                    if not release.wait(timeout=10):
                        raise TimeoutError()
                    return original_save(instance, *args, **kwargs)

                def save():
                    try:
                        with restricted():
                            payload = {"name": f"Test {method}", "priceType": "exact", "priceMin": 777}
                            return getattr(editor, method)(path, payload, format="json")
                    finally:
                        connections.close_all()

                with patch.object(m.Service, "save", pause), ThreadPoolExecutor(max_workers=2) as pool:
                    writer = pool.submit(save)
                    try:
                        self.assertTrue(started.wait(timeout=5))
                        # The ordinary editor has not saved yet, but has
                        # already locked the tenant catalogue for this write.
                        with self.assertRaises(OperationalError) as blocked:
                            with transaction.atomic():
                                m.Company.objects.select_for_update(nowait=True).get(pk=self.company.pk)
                        self.assertEqual(blocked.exception.__cause__.sqlstate, "55P03")
                        worker = pool.submit(self.worker)
                    finally:
                        release.set()
                    response = writer.result(timeout=5)
                    self.assertEqual(response.status_code, 201 if method == "post" else 200)
                    self.assertTrue(worker.result(timeout=5))
                self.assertEqual(Job.objects.get(pk=key).error_code, "duplicate_name")
                self.assertEqual(m.Service.objects.get(name=f"Test {method}").price_min, 777)
                self.assertFalse(m.Service.objects.filter(name="Первая услуга").exists())
