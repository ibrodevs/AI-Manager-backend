"""Ordinary authenticated API cases on isolated synthetic company records."""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework import serializers
from rest_framework.test import APIClient

from .. import models as m
from ..auth import cipher, digest, issue_session
from ..platform5.access import company_scope
from ..platform5.plans_models import CompanyPlanAccess, PlanDefinition, PlanVersion
from .events import emit
from .models import GatewayAudit, GatewayCall, GatewayConsent, GatewaySession, GatewayTenantPolicy
from .types import Operation


BASE = "/api/v1/ai-gateway/"


@override_settings(GATEWAY6_SYNTHETIC_ENABLED=True)
class GatewayBoundaryTests(TestCase):
    def setUp(self):
        now = timezone.now()
        self.company = m.Company.objects.create(name="Gateway synthetic company", status="active")
        self.other = m.Company.objects.create(name="Other synthetic company", status="active")
        self.owner = self.make_user("gateway.owner@example.invalid")
        self.staff = self.make_user("gateway.staff@example.invalid")
        definition = PlanDefinition.objects.create(code="gateway")
        self.plan = PlanVersion.objects.create(plan=definition, version=1, label="Synthetic plan",
                                               limits={"apiAccess": True, "assistantModes": ["booking"], "channels": ["widget"],
                                                       "features": ["crm", "calendar", "clinic", "widget"]})
        with company_scope(self.company.pk):
            self.member = m.Membership.objects.create(company=self.company, user=self.owner, role="owner")
            m.Membership.objects.create(company=self.company, user=self.staff, role="staff")
            self.conversation = m.Conversation.objects.create(company=self.company, external_id="s6-boundary")
            self.config = m.AssistantConfigurationVersion.objects.create(company=self.company, version=1,
                                                                       configuration={"mode": "booking"})
            m.Questionnaire.objects.create(company=self.company, version=1, status="published", published_at=now,
                                           snapshot={"fields": {"company.name": "Gateway synthetic company"}})
            m.Questionnaire.objects.create(company=self.company, version=2, status="draft",
                                           fields={"company.name": "Unpublished synthetic content"})
            self.policy = GatewayTenantPolicy.objects.create(company=self.company, synthetic_enabled=True)
            self.consent = GatewayConsent.objects.create(company=self.company, conversation=self.conversation,
                                                        granted_by=self.owner, expires_at=now + timedelta(minutes=30))
            self.access = CompanyPlanAccess.objects.create(company=self.company, version=self.plan,
                                                           active=True, starts_at=now - timedelta(hours=1),
                                                           ends_at=now + timedelta(hours=1))
        with company_scope(self.other.pk):
            self.other_conversation = m.Conversation.objects.create(company=self.other, external_id="s6-unrelated")
        self.client, self.token = self.auth(self.owner)

    def make_user(self, username):
        user = get_user_model().objects.create_user(username=username, email=username)
        m.MFADevice.objects.create(user=user, encrypted_secret="synthetic fixture", confirmed=True)
        return user

    def auth(self, actor, *, verified=True):
        client = APIClient()
        token = issue_session(actor, verified=verified)
        client.credentials(HTTP_AUTHORIZATION="Bearer " + token, HTTP_X_COMPANY_ID=str(self.company.pk))
        return client, token

    def foreign_client(self):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + self.token, HTTP_X_COMPANY_ID=str(self.other.pk))
        return client

    def start(self):
        result = self.client.post(BASE + "start/", {"conversationId": str(self.conversation.pk)}, format="json")
        self.assertEqual(result.status_code, 200, result.data)
        return result.data["sessionId"]

    def invoke(self, sid, operation="get_company_info", params=None, key=None):
        args = {"sessionId": sid, "operation": operation, "arguments": params or {}}
        if key is not None:
            args["idempotencyKey"] = key
        return self.client.post(BASE + "invoke/", args, format="json")

    def test_private_scope_and_mode_never_claims_provider_connected(self):
        self.assertIn(APIClient().get(BASE + "status/").status_code, (401, 403))
        denied, _ = self.auth(self.staff)
        self.assertEqual(denied.get(BASE + "status/").status_code, 404)
        response = self.client.get(BASE + "status/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["assistantConfigVersion"], "1")
        self.assertEqual(response.data["providerStatus"], "not_connected")
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertEqual(self.foreign_client().get(BASE + "status/").status_code, 404)
        self.assertEqual(self.client.post(BASE + "start/", {"conversationId": str(self.other_conversation.pk)}, format="json").status_code, 404)

    def test_live_revocation_policy_consents_and_assigned_envelope_rechecked(self):
        sid = self.start()
        self.assertEqual(sid, self.start())
        published = self.invoke(sid)
        self.assertEqual(published.status_code, 200, published.data)
        self.assertEqual(published.data["result"]["name"], "Gateway synthetic company")
        self.assertEqual(published.data["result"]["version"], 1)
        allowed = ("gateway_consent_required", "gateway_mode_denied", "gateway_plan_denied", "gateway_unavailable")
        with company_scope(self.company.pk):
            GatewayConsent.objects.filter(pk=self.consent.pk).update(revoked_at=timezone.now())
        result = self.invoke(sid)
        self.assertEqual((result.status_code, result.data["code"]), (403, allowed[0]))
        with company_scope(self.company.pk):
            GatewayConsent.objects.filter(pk=self.consent.pk).update(revoked_at=None)
            m.AssistantConfigurationVersion.objects.filter(pk=self.config.pk).update(configuration={"mode": "off"})
        result = self.invoke(sid)
        self.assertEqual((result.status_code, result.data["code"]), (403, allowed[1]))
        with company_scope(self.company.pk):
            m.AssistantConfigurationVersion.objects.filter(pk=self.config.pk).update(configuration={"mode": "booking"})
            CompanyPlanAccess.objects.filter(pk=self.access.pk).update(active=False)
        result = self.invoke(sid)
        self.assertEqual((result.status_code, result.data["code"]), (403, allowed[2]))
        with company_scope(self.company.pk):
            CompanyPlanAccess.objects.filter(pk=self.access.pk).update(active=True)
        with override_settings(GATEWAY6_SYNTHETIC_ENABLED=False):
            result = self.invoke(sid)
            self.assertEqual((result.status_code, result.data["code"]), (503, allowed[3]))
        limits = self.plan.limits.copy()
        PlanVersion.objects.filter(pk=self.plan.pk).update(limits={**limits, "apiAccess": False})
        result = self.invoke(sid)
        self.assertEqual((result.status_code, result.data["code"]), (403, "gateway_plan_denied"))
        PlanVersion.objects.filter(pk=self.plan.pk).update(limits=limits)
        m.AccessSession.objects.filter(token_hash=digest(self.token)).update(revoked_at=timezone.now())
        self.assertEqual(self.invoke(sid).status_code, 401)

    def test_real_comm_mutation_replays_and_logs_only_bounded_metadata(self):
        sid = self.start()
        sent = self.invoke(sid, "save_summary", {"text": "Confidential example.invalid"}, "fixture-action-00001")
        self.assertEqual(sent.status_code, 200, sent.data)
        replay = self.invoke(sid, "save_summary", {"text": "Confidential example.invalid"}, "fixture-action-00001")
        self.assertEqual(replay.status_code, 200, replay.data)
        self.assertTrue(replay.data["replayed"])
        self.assertEqual(replay.data["result"], sent.data["result"])
        conflict = self.invoke(sid, "save_summary", {"text": "A different synthetic summary"}, "fixture-action-00001")
        self.assertEqual((conflict.status_code, conflict.data["code"]), (409, "gateway_conflict"))
        self.assertEqual(self.invoke(sid, "save_summary", {"text": "No key"}).status_code, 400)
        with company_scope(self.company.pk):
            row = GatewayCall.objects.get(company=self.company)
            self.assertNotIn("fixture-action-00001", row.key_tag)
            self.assertNotIn("Confidential", row.result_sealed)
            GatewayConsent.objects.filter(pk=self.consent.pk).update(revoked_at=timezone.now())
        rejected = self.invoke(sid, "save_summary", {"text": "Confidential example.invalid"}, "fixture-action-00001")
        self.assertEqual((rejected.status_code, rejected.data["code"]), (403, "gateway_consent_required"))
        audit = self.client.get(BASE + "status/").data["history"]
        self.assertTrue({"succeeded", "replayed", "rejected"} <= {a["status"] for a in audit})
        self.assertNotIn("Confidential", str(audit))
        self.assertNotIn("fixture-action-00001", str(audit))

    def test_denied_stale_owner_auth_and_sanitized_failures(self):
        sid = self.start()
        with company_scope(self.company.pk):
            m.Membership.objects.filter(pk=self.member.pk).update(role="staff")
        self.assertEqual(self.invoke(sid).status_code, 404)
        with company_scope(self.company.pk):
            m.Membership.objects.filter(pk=self.member.pk).update(role="owner")
        self.assertEqual(self.invoke(sid).status_code, 200)
        with override_settings(GATEWAY6_SYNTHETIC_ENABLED=False):
            self.assertFalse(self.client.get(BASE + "status/").data["syntheticEnabled"])
        m.AccessSession.objects.filter(token_hash=digest(self.token)).update(mfa_verified_at=timezone.now() - timedelta(hours=1))
        self.assertEqual(self.invoke(sid).status_code, 403)

    def test_failed_operation_rolls_back_and_diagnostics_are_bounded(self):
        sid = self.start()

        class Out(serializers.Serializer):
            id = serializers.UUIDField()

        def broken(ctx, args):
            m.Contact.objects.create(company=ctx.company, name="Synthetic rollback")
            raise RuntimeError("Internal data not for diagnostics")

        with patch("core.gateway6.gateway.operations", return_value={
            "save_summary": Operation(serializers.Serializer, Out, broken, mutates=True),
        }), patch("core.gateway6.gateway.MAX_AUDIT", 2):
            failed = self.invoke(sid, "save_summary", key="fixture-failure-01")
            self.assertEqual((failed.status_code, failed.data["code"]), (503, "gateway_unavailable"))
            self.assertNotIn("Internal data", str(failed.data))
            for _ in range(3):
                self.assertEqual(self.invoke(sid, "save_summary", key="fixture-failure-01").status_code, 503)
        with company_scope(self.company.pk):
            self.assertFalse(GatewayCall.objects.filter(company=self.company).exists())
            self.assertFalse(m.Contact.objects.filter(company=self.company, name="Synthetic rollback").exists())
            self.assertLessEqual(GatewayAudit.objects.filter(company=self.company).count(), 2)

    def test_authenticated_gateway_on_postgresql_restricted_role(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL FORCE RLS required")
        with connection.cursor() as cursor:
            cursor.execute("SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname=current_user")
            if not cursor.fetchone()[0]:
                self.skipTest("Django test migration user cannot create a disposable test role")
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("CREATE ROLE s6_gateway_lab_role NOLOGIN NOSUPERUSER NOBYPASSRLS")
                cursor.execute("GRANT USAGE ON SCHEMA public TO s6_gateway_lab_role")
                cursor.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO s6_gateway_lab_role")
                cursor.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO s6_gateway_lab_role")
                cursor.execute("SET LOCAL ROLE s6_gateway_lab_role")
                cursor.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user")
                self.assertEqual(cursor.fetchone(), (False, False))
            try:
                sid = self.start()
                for operation in ("get_company_info", "find_customer"):
                    response = self.invoke(sid, operation)
                    self.assertEqual(response.status_code, 200, response.data)
                saved = self.invoke(sid, "save_summary", {"text": "Local test only"}, "runtime-verify-001")
                self.assertEqual(saved.status_code, 200, saved.data)
                self.assertEqual(self.foreign_client().get(BASE + "status/").status_code, 404)
                self.assertEqual(self.client.post(BASE + "start/", {"conversationId": str(self.other_conversation.pk)},
                                                        format="json").status_code, 404)
                # Switching to a second company legitimately owned by the
                # same account must not transfer its prior conversation session.
                with company_scope(self.other.pk):
                    m.Membership.objects.create(company=self.other, user=self.owner, role="owner")
                other = self.foreign_client()
                self.assertEqual(other.get(BASE + "status/").status_code, 200)
                for operation in ("get_company_info", "find_customer", "save_summary"):
                    foreign = other.post(BASE + "invoke/", {
                        "sessionId": sid, "operation": operation, "arguments": {},
                    }, format="json")
                    self.assertEqual((foreign.status_code, foreign.data["code"]), (404, "gateway_not_found"))
            finally:
                with connection.cursor() as cursor:
                    cursor.execute("RESET ROLE")
            transaction.set_rollback(True)

    def test_same_owner_resumes_expired_open_dialogue_without_resetting_ledger(self):
        sid = self.start()
        payload = {"text": "Resumable synthetic result"}
        saved = self.invoke(sid, "save_summary", payload, "lifecycle-test-001")
        self.assertEqual(saved.status_code, 200, saved.data)
        first_client, first_token = self.client, self.token
        new_client, _ = self.auth(self.owner)
        self.client = new_client
        blocked = self.client.post(BASE + "start/", {"conversationId": self.conversation.pk}, format="json")
        self.assertEqual(blocked.status_code, 409)
        m.AccessSession.objects.filter(token_hash=digest(first_token)).update(expires_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(self.start(), sid)
        denied = first_client.post(BASE + "invoke/", {"sessionId": sid, "operation": "get_company_info", "arguments": {}}, format="json")
        self.assertEqual(denied.status_code, 401)
        replay = self.invoke(sid, "save_summary", payload, "lifecycle-test-001")
        self.assertTrue(replay.data["replayed"], replay.data)
        self.assertEqual(replay.data["result"], saved.data["result"])
        with company_scope(self.company.pk):
            call = GatewayCall.objects.get(company=self.company)
            key = cipher()
            encrypted = key.encrypt_at_time(key.decrypt(call.result_sealed.encode()), int(timezone.now().timestamp()) - 1201)
            GatewayCall.objects.filter(pk=call.pk).update(result_sealed=encrypted.decode())
        expired = self.invoke(sid, "save_summary", payload, "lifecycle-test-001")
        self.assertEqual((expired.status_code, expired.data["code"]), (409, "gateway_replay_unavailable"))
        with company_scope(self.company.pk):
            self.assertEqual(GatewayCall.objects.filter(company=self.company).count(), 1)
            GatewayConsent.objects.filter(pk=self.consent.pk).update(revoked_at=timezone.now())
            current_auth_id = GatewaySession.objects.get(pk=sid).auth_session_id
        m.AccessSession.objects.filter(pk=current_auth_id).update(revoked_at=timezone.now())
        self.client, _ = self.auth(self.owner)
        revoked = self.client.post(BASE + "start/", {"conversationId": self.conversation.pk}, format="json")
        self.assertEqual((revoked.status_code, revoked.data["code"]), (403, "gateway_consent_required"))

    def test_expired_access_row_cleanup_preserves_session_identity_and_replay(self):
        sid = self.start()
        payload = {"text": "Synthetic cleanup fixture"}
        self.assertEqual(self.invoke(sid, "save_summary", payload, "cleanup-test-001").status_code, 200)
        with company_scope(self.company.pk):
            m.AccessSession.objects.filter(token_hash=digest(self.token)).update(revoked_at=timezone.now())
            m.AccessSession.objects.filter(token_hash=digest(self.token)).delete()
            self.assertIsNone(GatewaySession.objects.get(pk=sid).auth_session_id)
        self.client, _ = self.auth(self.owner)
        self.assertEqual(self.start(), sid)
        self.assertTrue(self.invoke(sid, "save_summary", payload, "cleanup-test-001").data["replayed"])

    def test_status_lists_only_safe_event_fields_in_own_company(self):
        sid = self.start()
        with company_scope(self.company.pk):
            own = emit(self.company.pk, "conversation.started", self.conversation.pk, key="status-list-own",
                       correlation_id=sid, conversation_id=self.conversation.pk)
        with company_scope(self.other.pk):
            other = emit(self.other.pk, "conversation.started", self.other_conversation.pk, key="status-list-other",
                 correlation_id=uuid4(), conversation_id=self.other_conversation.pk, schedule=False)
        response = self.client.get(BASE + "status/")
        self.assertEqual(response.status_code, 200, response.data)
        events_by_id = {event["id"]: event for event in response.data["events"]}
        self.assertNotIn(str(other.pk), events_by_id)
        event = events_by_id[str(own.pk)]
        self.assertEqual((event["id"], event["correlationId"], event["attempts"]), (str(own.pk), sid, 0))
        self.assertEqual(event["state"], "queued")
        self.assertIsNone(event["processedAt"])
        self.assertEqual(set(event), {"id", "kind", "objectId", "conversationId", "correlationId", "schemaVersion",
                                     "occurredAt", "processedAt", "state", "attempts", "code"})

    def test_private_owner_grant_creates_one_real_dialogue_and_binds_event(self):
        until = timezone.now() + timedelta(minutes=10)
        with company_scope(self.company.pk):
            grant = GatewayConsent.objects.create(company=self.company, granted_by=self.owner,
                                                  allow_create_dialog=True, expires_at=until)
            cancelled = GatewayConsent.objects.create(company=self.company, granted_by=self.owner,
                                                      allow_create_dialog=True, expires_at=until, revoked_at=timezone.now())
        route = BASE + "start/"
        for invalid in ({}, {"conversationId": self.conversation.pk, "consentId": grant.pk}):
            self.assertEqual(self.client.post(route, invalid, format="json").status_code, 400)
        denied = self.client.post(route, {"consentId": cancelled.pk}, format="json")
        self.assertEqual((denied.status_code, denied.data["code"]), (403, "gateway_consent_required"))
        first = self.client.post(route, {"consentId": grant.pk}, format="json")
        self.assertEqual(first.status_code, 200, first.data)
        second = self.client.post(route, {"consentId": grant.pk}, format="json")
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(first.data, second.data)
        self.assertNotEqual(first.data["conversationId"], str(self.conversation.pk))
        with company_scope(self.company.pk):
            row = GatewayConsent.objects.get(pk=grant.pk)
            self.assertEqual(str(row.conversation_id), first.data["conversationId"])
            self.assertEqual(m.Conversation.objects.filter(company=self.company, external_id=f"gateway6-consent:{grant.pk}").count(), 1)
            self.assertIsNone(GatewayConsent.objects.get(pk=cancelled.pk).conversation_id)
        activity = self.client.get(BASE + "status/").data["events"]
        event = next(item for item in activity if item["kind"] == "conversation.started" and
                     item["conversationId"] == first.data["conversationId"])
        self.assertEqual(event["correlationId"], first.data["sessionId"])
