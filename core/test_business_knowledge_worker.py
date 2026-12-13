"""Existing HTTP contract + queue on inert, synthetic files; no external adapters."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .business_knowledge import knowledge_snapshot
from .business_knowledge_worker import FILE_JOB, MAX_PENDING
from .communications.delivery import MAX_ATTEMPTS, process_next
from .communications.delivery_worker import tick
from .communications.models_delivery import DeliveryJob, DeliveryTransition
from .knowledge_extract import MAX_FILE, MAX_TEXT, extract
from .test_business_knowledge import BASE, pdf_example, zipped

UPLOAD = BASE + "documents/upload/?background=1"
ENTRIES = BASE + "entries/"
PARSER = "core.business_knowledge_worker.extract"


class KnowledgeFixtures:
    def setUp(self):
        self.user = get_user_model().objects.create_user("author@example.invalid")
        self.company = m.Company.objects.create(name="Synthetic catalogue")
        self.member = m.Membership.objects.create(company=self.company, user=self.user, role="owner")
        self.client = self.auth(self.user, self.company)

        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("""
                    DO $$ BEGIN
                      IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='allmanager_knowledge_test') THEN
                        CREATE ROLE allmanager_knowledge_test NOLOGIN NOSUPERUSER NOBYPASSRLS NOCREATEROLE;
                      END IF;
                    END $$
                """)
                cursor.execute("GRANT USAGE ON SCHEMA public TO allmanager_knowledge_test")
                cursor.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO allmanager_knowledge_test")
                cursor.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO allmanager_knowledge_test")

    def auth(self, user, company):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(user, True), HTTP_X_COMPANY_ID=str(company.pk))
        return client

    def upload(self, raw=b"Synthetic instructions", name="kb.txt", key=None, kind="document"):
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE allmanager_knowledge_test")
            try:
                return self.client.post(UPLOAD, {
                    "file": SimpleUploadedFile(name, raw), "kind": kind, "requestId": str(key or uuid4()),
                }, format="multipart")
            finally:
                cursor.execute("RESET ROLE")

    def poll(self, entry_id):
        result = self.client.get(ENTRIES, {"id": entry_id})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.data["count"], 1)
        return result.data["items"][0]

    def task(self):
        return DeliveryJob.objects.get(company=self.company, kind=FILE_JOB)


class UnavailableStorageTests(KnowledgeFixtures, TestCase):
    def test_unprotected_database_never_receives_an_upload_buffer(self):
        # The ordinary Django test connection owns its database. Production
        # must instead use the restricted runtime role tested below.
        response = self.client.post(UPLOAD, {
            "file": SimpleUploadedFile("brief.txt", b"Example"), "requestId": str(uuid4())})
        self.assertEqual(response.status_code, 503)
        self.assertFalse(m.KnowledgeEntry.objects.exists())
        self.assertFalse(DeliveryJob.objects.filter(kind=FILE_JOB).exists())


@skipUnless(connection.vendor == "postgresql", "Background file buffers require FORCE RLS")
@override_settings(COMMUNICATIONS_OUTBOUND_ENABLED=False)
class KnowledgeWorkerTests(KnowledgeFixtures, TestCase):
    def test_submission_seals_input_and_replays_without_extra_tasks_or_publication(self):
        key = uuid4()
        raw = b"Sample conversation: synthetic@example.invalid"
        with patch(PARSER) as parser, patch("core.business_knowledge.extract") as inline:
            result = self.upload(raw, "sample-call.txt", key, "dialogue")
            self.assertEqual(result.status_code, 201, result.data)
            row = m.KnowledgeEntry.objects.get()
            self.assertEqual((result.data["body"], result.data["status"], row.assistant_allowed), ("", "queued", False))
            self.assertIsNotNone(row.pending_until)
            self.assertNotIn(raw, bytes(row.pending_file))
            self.assertNotIn("pending_file", str(result.data))
            self.assertEqual(self.poll(str(row.pk))["status"], "queued")
            self.assertEqual(self.upload(raw, "sample-call.txt", key, "dialogue").data["id"], str(row.pk))
            self.assertEqual(self.upload(b"Different file", "sample-call.txt", key, "dialogue").status_code, 409)
            self.assertEqual(m.KnowledgeEntry.objects.count(), 1)
            self.assertEqual(self.task().payload, {"entryId": str(row.pk)})
            self.assertEqual(knowledge_snapshot(self)["entries"], [])
            self.assertEqual(self.client.patch(ENTRIES + str(row.pk) + "/", {"body": "Changed"}, format="json").status_code, 409)
            parser.assert_not_called()
            inline.assert_not_called()
        self.assertEqual(tick(self.company.pk)["failed"], 0)
        row.refresh_from_db()
        self.assertEqual((row.status, row.pending_file, row.pending_until), ("ready", None, None))
        self.assertEqual(self.poll(str(row.pk))["body"], "Sample conversation: [контакт скрыт]")
        self.assertEqual(self.task().status, "saved")
        self.assertEqual(self.upload(raw, "sample-call.txt", key, "dialogue").data["status"], "ready")
        self.assertEqual(list(DeliveryTransition.objects.filter(job=self.task()).order_by("created_at").values_list(
            "status", flat=True)), ["queued", "processing", "saved"])
        self.assertEqual(knowledge_snapshot(self)["entries"], [])
        trace = str(list(DeliveryJob.objects.values("payload", "idempotency_key", "result_code"))) + str(
            list(m.Audit.objects.values("before", "after")))
        for value in ("sample-call.txt", "synthetic@example.invalid", "Sample conversation"):
            self.assertNotIn(value, trace)
        self.assertEqual(self.client.patch(ENTRIES + str(row.pk) + "/", {"assistantAllowed": True}, format="json").status_code, 200)
        self.assertEqual(knowledge_snapshot(self)["entries"][0]["id"], str(row.pk))
        self.assertEqual(self.client.get(BASE + "published/").status_code, 404)

    def test_all_five_formats_use_the_existing_bounded_offline_parser(self):
        docx = zipped("word/document.xml", b'<w:document xmlns:w="urn:word"><w:p><w:t>Sample text</w:t></w:p></w:document>')
        xlsx = zipped("xl/worksheets/sheet1.xml", b'<worksheet><sheetData><row><c r="A1" t="inlineStr"><is><t>Sample</t></is></c></row></sheetData></worksheet>')
        for name, data, expected in (("brief.txt", b"Sample", "Sample"), ("brief.docx", docx, "Sample text"),
                                     ("brief.csv", b"Title,Price\nSample,21", "Sample"), ("brief.xlsx", xlsx, "Sample"),
                                     ("brief.pdf", pdf_example(), "Local documentation")):
            with self.subTest(name=name):
                response = self.upload(data, name)
                self.assertEqual(response.status_code, 201)
                self.assertEqual(tick(self.company.pk)["failed"], 0)
                self.assertIn(expected, self.poll(response.data["id"])["body"])

    def test_unreadable_or_overlong_text_clears_private_input_without_exposing_content(self):
        for data in (b"   ", b"x" * (MAX_TEXT + 1)):
            result = self.upload(data)
            self.assertEqual(result.status_code, 201)
            self.assertTrue(process_next(self.company.pk))
            row = m.KnowledgeEntry.objects.get(pk=result.data["id"])
            self.assertEqual((row.status, row.body, row.pending_file, row.pending_until), ("failed", "", None, None))
            task = DeliveryJob.objects.get(kind=FILE_JOB, payload__entryId=result.data["id"])
            self.assertEqual((task.status, task.result_code), ("dead", "file_unreadable"))

    def test_bounds_are_applied_before_adding_to_the_queue(self):
        self.assertEqual(self.upload(b"A", "brief.rtf").status_code, 400)
        self.assertEqual(self.upload(b"A" * (MAX_FILE + 1)).status_code, 400)
        self.assertEqual(self.client.post(UPLOAD, {"file": SimpleUploadedFile("note.txt", b"A")}).status_code, 400)
        self.assertFalse(m.KnowledgeEntry.objects.exists())
        for _ in range(MAX_PENDING):
            self.assertEqual(self.upload().status_code, 201)
        self.assertEqual(self.upload().status_code, 409)
        self.assertEqual(DeliveryJob.objects.filter(kind=FILE_JOB).count(), MAX_PENDING)

    def test_author_rights_rechecked_before_read_and_before_commit(self):
        self.member.role = "admin"
        self.member.permissions = {"edit_questionnaire": True}
        self.member.save()
        key = self.upload().data["id"]
        self.member.permissions = {}
        self.member.save()
        with patch(PARSER) as parser:
            self.assertTrue(process_next(self.company.pk))
            parser.assert_not_called()
        self.assertEqual(self.poll(key)["status"], "cancelled")
        self.assertEqual(self.upload().status_code, 403)
        self.member.permissions = {"edit_questionnaire": True}
        self.member.save()
        second = self.upload().data["id"]

        def revoked(source):
            self.member.disabled_at = timezone.now()
            self.member.save()
            return extract(source)

        with patch(PARSER, side_effect=revoked):
            self.assertTrue(process_next(self.company.pk))
        row = m.KnowledgeEntry.objects.get(pk=second)
        self.assertEqual((row.status, row.body, row.pending_file), ("cancelled", "", None))

    def test_other_company_never_receives_a_result_or_an_existing_request(self):
        key = uuid4()
        own = self.upload(key=key).data["id"]
        other = m.Company.objects.create(name="Separate synthetic catalogue")
        m.Membership.objects.create(company=other, user=self.user, role="owner")
        self.client = self.auth(self.user, other)
        self.assertEqual(self.client.get(ENTRIES, {"id": own}).data["items"], [])
        self.assertEqual(self.client.get(ENTRIES, {"id": "invalid"}).status_code, 400)
        self.assertEqual(self.client.delete(ENTRIES + own + "/").status_code, 404)
        foreign = self.upload(key=key).data["id"]
        self.assertNotEqual(own, foreign)
        self.assertTrue(process_next(other.pk))
        self.assertEqual(self.poll(foreign)["status"], "ready")
        self.assertEqual(m.KnowledgeEntry.objects.get(pk=own).status, "queued")

    def test_archive_or_delete_discards_upload_before_background_work(self):
        for action in ("archive", "delete"):
            key = uuid4()
            row_id = self.upload(key=key).data["id"]
            endpoint = ENTRIES + row_id + "/"
            if action == "archive":
                self.assertEqual(self.client.post(endpoint + "archive/").status_code, 200)
            else:
                self.assertEqual(self.client.delete(endpoint).status_code, 204)
            row = m.KnowledgeEntry.objects.get(pk=row_id)
            self.assertEqual((row.pending_file, row.pending_until, row.body, row.status), (None, None, "", "cancelled"))
            self.assertEqual(self.upload(key=key).status_code, 404)
        with patch(PARSER) as parser:
            self.assertEqual(tick(self.company.pk)["failed"], 0)
            parser.assert_not_called()
        self.assertEqual(DeliveryJob.objects.filter(kind=FILE_JOB, status="suppressed").count(), 2)

    def test_expiry_and_inactive_company_cleanup_run_even_without_new_http(self):
        self.upload()
        m.KnowledgeEntry.objects.update(pending_until=timezone.now() - timedelta(seconds=1))
        with patch(PARSER) as parser:
            self.assertEqual(tick(self.company.pk)["failed"], 0)
            row = m.KnowledgeEntry.objects.get()
            self.assertEqual((row.status, row.pending_file, self.task().status), ("expired", None, "suppressed"))
            second = self.upload().data["id"]
            self.company.status = "closed"
            self.company.archived_at = timezone.now()
            self.company.save()
            self.assertEqual(tick()["failed"], 0)
            parser.assert_not_called()
        row = m.KnowledgeEntry.objects.get(pk=second)
        self.assertEqual((row.status, row.pending_file), ("cancelled", None))

    def test_worker_restart_reclaims_only_local_work_with_a_bounded_retry_budget(self):
        first = self.upload().data["id"]
        second = self.upload().data["id"]
        stale = timezone.now() - timedelta(seconds=2)
        for key, count in ((first, 1), (second, MAX_ATTEMPTS)):
            DeliveryJob.objects.filter(kind=FILE_JOB, payload__entryId=key).update(
                status="processing", attempts=count, lease_until=stale)
        self.assertTrue(process_next(self.company.pk))
        self.assertEqual(self.poll(first)["status"], "ready")
        self.assertEqual(self.poll(second)["status"], "failed")
        self.assertFalse(m.KnowledgeEntry.objects.filter(pending_file__isnull=False).exists())
        self.assertEqual(DeliveryJob.objects.get(kind=FILE_JOB, status="saved").attempts, 2)
        self.assertEqual(DeliveryJob.objects.get(kind=FILE_JOB, status="dead").attempts, MAX_ATTEMPTS)

    def test_expired_claim_cannot_commit_late_and_is_processed_only_once(self):
        self.upload()

        def delayed(source):
            DeliveryJob.objects.filter(pk=self.task().pk).update(lease_until=timezone.now() - timedelta(seconds=1))
            return extract(source)

        with patch(PARSER, side_effect=delayed):
            self.assertTrue(process_next(self.company.pk))
        self.assertEqual(m.KnowledgeEntry.objects.get().status, "queued")
        self.assertTrue(process_next(self.company.pk))
        self.assertEqual(m.KnowledgeEntry.objects.get().status, "ready")
        self.assertEqual(m.Audit.objects.filter(action="kb.file.ready").count(), 1)


@skipUnless(connection.vendor == "postgresql", "Two independent connections need PostgreSQL")
class ConcurrentKnowledgeDeletion(KnowledgeFixtures, TransactionTestCase):
    def test_delete_while_local_parser_is_busy_does_not_resurrect_text(self):
        entry_id = self.upload().data["id"]
        parsing, resume = Event(), Event()

        def paused(source):
            parsing.set()
            if not resume.wait(timeout=10):
                raise TimeoutError()
            return extract(source)

        def process():
            try:
                return process_next(self.company.pk)
            finally:
                connections.close_all()

        with patch(PARSER, side_effect=paused), ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(process)
            try:
                self.assertTrue(parsing.wait(timeout=5))
                self.assertEqual(self.client.delete(ENTRIES + entry_id + "/").status_code, 204)
            finally:
                resume.set()
            self.assertTrue(future.result(timeout=5))
        row = m.KnowledgeEntry.objects.get(pk=entry_id)
        self.assertIsNotNone(row.deleted_at)
        self.assertEqual((row.status, row.body, row.pending_file), ("cancelled", "", None))
        self.assertEqual(self.task().status, "suppressed")
        self.assertFalse(m.Audit.objects.filter(action="kb.file.ready").exists())
