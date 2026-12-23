"""PostgreSQL-only checks of the telephony policies (TEL 07, TEL 10, TEL 20, INF 06).
These run as the table owner and switch to a NOBYPASSRLS role, like the existing RLS tests."""

from datetime import timedelta
from unittest.mock import patch

from django.db import connection
from unittest import skipUnless

from django.test import TestCase
from django.utils import timezone

from . import models as m
from .telephony import expire_stale_calls, sha256
from .voice_calls import purge_recordings, summarize


@skipUnless(connection.vendor == "postgresql", "telephony RLS needs PostgreSQL")
class TelephonyRlsTests(TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        with connection.cursor() as c:
            c.execute(
                "DO $$ BEGIN IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='allmanager_rls_test') "
                "THEN CREATE ROLE allmanager_rls_test NOLOGIN NOSUPERUSER NOBYPASSRLS; END IF; END $$"
            )
            c.execute("GRANT USAGE ON SCHEMA public TO allmanager_rls_test")
            c.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO allmanager_rls_test")

    def setUp(self):
        self.a = m.Company.objects.create(name="A")
        self.b = m.Company.objects.create(name="B")
        self.num_a = m.PhoneNumber.objects.create(company=self.a, e164="+996555100100", trunk_id="t1")
        m.PhoneNumber.objects.create(company=self.b, e164="+996555100200", trunk_id="t2")
        self.call_a = m.Call.objects.create(
            company=self.a, number=self.num_a, caller="", external_id="rls-a", state="active",
            session_token_hash=sha256("token-a"), session_expires_at=timezone.now() + timedelta(hours=1),
            lease_expires_at=timezone.now() - timedelta(seconds=5),
        )
        m.Call.objects.create(company=self.b, caller="", external_id="rls-b", state="received")

    def as_role(self, sql, params=()):
        """Runs one query as the non-bypass role inside this test transaction."""
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE allmanager_rls_test")
            try:
                cursor.execute(sql, params)
                return cursor.fetchall()
            finally:
                cursor.execute("RESET ROLE")

    def test_routing_sees_only_the_dialed_number(self):
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE allmanager_rls_test")
            try:
                cursor.execute("SELECT set_config('app.voice_route_e164', %s, true)", ["+996555100100"])
                cursor.execute("SELECT e164 FROM core_phonenumber")
                self.assertEqual([r[0] for r in cursor.fetchall()], ["+996555100100"])
                cursor.execute("SELECT set_config('app.voice_route_e164', '', true)")
                cursor.execute("SELECT count(*) FROM core_phonenumber")
                self.assertEqual(cursor.fetchone()[0], 0)
            finally:
                cursor.execute("RESET ROLE")

    def test_call_is_visible_only_through_its_own_session_token_hash(self):
        def visible(token):
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL ROLE allmanager_rls_test")
                try:
                    cursor.execute("SELECT set_config('app.voice_session_hash', %s, true)", [sha256(token)])
                    cursor.execute("SELECT external_id FROM core_call")
                    return [r[0] for r in cursor.fetchall()]
                finally:
                    cursor.execute("RESET ROLE")

        self.assertEqual(visible("token-a"), ["rls-a"])
        self.assertEqual(visible("token-unknown"), [])

    def test_lease_sweeper_policy_needs_its_own_flag(self):
        def open_expired(flag):
            with connection.cursor() as cursor:
                cursor.execute("SET LOCAL ROLE allmanager_rls_test")
                try:
                    cursor.execute("SELECT set_config('app.voice_sweeper', %s, true)", [flag])
                    cursor.execute("SELECT count(*) FROM core_call WHERE state IN ('received','connecting','active','transferring')")
                    return cursor.fetchone()[0]
                finally:
                    cursor.execute("RESET ROLE")

        self.assertEqual(open_expired(""), 0)
        self.assertEqual(open_expired("on"), 1)

    def test_tenant_policy_hides_other_companies_events_and_calls(self):
        m.CallEvent.objects.create(company=self.b, event_id="evt-b", kind="call.active", sequence=1, occurred_at=timezone.now(), body_sha256="0" * 64, payload={}, result="applied")
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE allmanager_rls_test")
            try:
                cursor.execute("SELECT set_config('app.company_id', %s, true)", [str(self.a.pk)])
                cursor.execute("SELECT count(*) FROM core_callevent")
                self.assertEqual(cursor.fetchone()[0], 0)
                cursor.execute("SELECT external_id FROM core_call")
                self.assertEqual([r[0] for r in cursor.fetchall()], ["rls-a"])
            finally:
                cursor.execute("RESET ROLE")

    # --- jobs and endpoints under a role like allmanager_runtime / allmanager_worker ---------------

    def become_worker(self):
        """The rest of this test transaction runs without BYPASSRLS, as in production."""
        with connection.cursor() as cursor:
            cursor.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO allmanager_rls_test")
            cursor.execute("SELECT set_config('app.company_id', '', true)")
            cursor.execute("SET LOCAL ROLE allmanager_rls_test")
        self.addCleanup(self.reset_role)

    def reset_role(self):
        with connection.cursor() as cursor:
            cursor.execute("RESET ROLE")

    def test_expired_lease_really_frees_the_line(self):
        self.become_worker()
        self.assertEqual(expire_stale_calls(), 1)
        self.assertEqual(expire_stale_calls(), 0)
        self.reset_role()
        self.call_a.refresh_from_db()
        self.assertEqual((self.call_a.state, self.call_a.end_reason, self.call_a.lease_expires_at), ("failed", "gateway_lost", None))

    def test_summary_and_retention_jobs_stay_inside_their_company(self):
        conversation = m.Conversation.objects.create(company=self.a, channel="phone")
        m.Message.objects.create(company=self.a, conversation=conversation, direction="in", author="client", body="Алло")
        m.Call.objects.filter(pk=self.call_a.pk).update(state="ended", postprocess_status="pending", conversation=conversation)
        for company, call in ((self.a, self.call_a), (self.b, m.Call.objects.get(external_id="rls-b"))):
            m.CallRecording.objects.create(company=company, call=call, object_key=f"{company.pk}/x", status="ready",
                                           retention_until=timezone.now() - timedelta(days=1))
        self.become_worker()
        self.assertEqual(summarize(self.b.pk, self.call_a.pk), "skipped")
        self.assertEqual(summarize(self.a.pk, self.call_a.pk), "facts")
        with patch("core.storage.delete") as delete:
            self.assertEqual(purge_recordings(self.a.pk), 1)
        delete.assert_called_once_with(f"{self.a.pk}/x")
        self.reset_role()
        self.assertEqual(m.CallRecording.objects.get(company=self.b).status, "ready")
