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

    def test_sweeper_can_finish_a_lease_as_a_restricted_worker_and_restore_scope(self):
        with connection.cursor() as cursor:
            cursor.execute("SET LOCAL ROLE allmanager_rls_test")
            try:
                self.assertEqual(expire_stale_calls(), 1)
                self.assertEqual(expire_stale_calls(), 0)
                cursor.execute("SELECT current_setting('app.voice_sweeper', true)")
                self.assertEqual(cursor.fetchone()[0], "off")
                self.assertFalse(m.Call.objects.exists())
            finally:
                cursor.execute("RESET ROLE")
        self.call_a.refresh_from_db()
        self.assertEqual((self.call_a.state, self.call_a.end_reason), ("failed", "gateway_lost"))
        self.assertIsNone(self.call_a.lease_expires_at)
        self.assertEqual(self.call_a.session_token_hash, "")
        self.assertEqual(m.Call.objects.get(company=self.b).state, "received")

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
