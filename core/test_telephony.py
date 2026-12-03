import json
import time
from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import models as m
from .telephony import expire_stale_calls, sign_service_request

KEYS = {"gw-1": "s3cret-gateway-key"}
TRUNK = "trunk-kg-1"
DIALED = "+996555100100"
CALLER = "+996555000777"


def fill_published(company, completeness=100, greeting="Здравствуйте, звонок записывается."):
    return m.Questionnaire.objects.create(
        company=company,
        version=1,
        status="published",
        completeness=completeness,
        fields={"style.greeting": greeting},
        snapshot={
            "services": [{"id": "svc-1", "name": "Замена масла", "synonyms": [], "priceType": "exact", "priceMin": 150000, "currency": "KGS", "active": True}],
            "faq": [],
            "branches": [],
            "staff": [],
        },
    )


@override_settings(
    VOICE_SERVICE_KEYS=KEYS,
    AI_OFFLINE_TEST_MODE=True,
    AI_PRIMARY_PROVIDER="offline_test",
    AI_FALLBACK_PROVIDER="",
)
class VoiceTelephonyTests(TestCase):
    def setUp(self):
        self.a = m.Company.objects.create(name="A", status="active", ai_mode="leads_only")
        self.b = m.Company.objects.create(name="B", status="active", ai_mode="leads_only")
        m.ServiceCredential.objects.create(key_id="gw-1")
        for company in (self.a, self.b):
            m.Moderation.objects.create(company=company, status="approved")
            m.Subscription.objects.create(
                company=company, period_end=timezone.now() + timedelta(days=30), paid=True, lines_total=2
            )
            fill_published(company)
        self.number_a = m.PhoneNumber.objects.create(company=self.a, e164=DIALED, trunk_id=TRUNK, lines=2)
        m.PhoneNumber.objects.create(company=self.b, e164="+996555100200", trunk_id="trunk-b", lines=1)
        self.client = APIClient()
        from django.core.cache import cache
        cache.clear()

    # --- helpers ----------------------------------------------------------------

    def post_signed(self, path, data=None, raw=None, key_id="gw-1", secret=KEYS["gw-1"], ts=None, headers=None):
        body = raw if raw is not None else json.dumps(data or {}).encode()
        stamp = str(int(time.time()) if ts is None else ts)
        signature = sign_service_request(secret, stamp, "POST", path, body)
        extra = {
            "HTTP_X_SERVICE_KEY_ID": key_id,
            "HTTP_X_SERVICE_TIMESTAMP": stamp,
            "HTTP_X_SERVICE_SIGNATURE": signature,
            **(headers or {}),
        }
        return self.client.post(path, body, content_type="application/json", **extra)

    def route(self, external="call-1", dialed=DIALED, caller=CALLER, trunk=TRUNK):
        return self.post_signed("/api/v1/voice/route/", {"trunkId": trunk, "dialed": dialed, "caller": caller, "externalCallId": external})

    def event(self, call_external, kind, sequence, company=None, event_id=None, occurred=None, payload=None, company_id=None):
        company = company or self.a
        body = {
            "schemaVersion": 2,
            "eventId": event_id or f"{call_external}-{kind}-{sequence}",
            "companyId": str(company_id or company.pk),
            "externalCallId": call_external,
            "kind": kind,
            "sequence": sequence,
            "occurredAt": (occurred or timezone.now()).isoformat(),
            "payload": payload or {},
            "traceId": "trace-1",
        }
        return self.post_signed("/api/v1/voice/events/", body)

    # --- TEL 07 routing, TEL 08 admission ---------------------------------------

    def test_known_number_and_trunk_route_to_the_company_with_hidden_caller(self):
        response = self.route(caller="")
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["allowed"])
        self.assertEqual(body["companyId"], str(self.a.pk))
        self.assertEqual(body["kbVersion"], 1)
        self.assertTrue(body["sessionToken"])
        call = m.Call.objects.get(pk=body["callId"])
        self.assertEqual((call.state, call.caller), ("received", ""))

    def test_unknown_number_or_wrong_trunk_gets_no_company_and_no_call(self):
        self.assertEqual(self.route(dialed="+996555999999").json(), {"allowed": False, "reason": "unknown_route"})
        self.assertEqual(self.route(trunk="other-trunk").json(), {"allowed": False, "reason": "unknown_route"})
        self.assertFalse(m.Call.objects.exists())

    def test_admission_refuses_disabled_ai_unpaid_and_unmoderated_companies(self):
        from django.core.cache import cache
        m.Company.objects.filter(pk=self.a.pk).update(ai_mode="off")
        self.assertEqual(self.route(external="off-1").json()["reason"], "ai_off")
        m.Company.objects.filter(pk=self.a.pk).update(ai_mode="leads_only")
        cache.clear()  # admission is cached for 10 s by design (TEL 08)
        m.Subscription.objects.filter(company=self.a).update(paid=False)
        self.assertEqual(self.route(external="unpaid-1").json()["reason"], "billing_inactive")
        m.Subscription.objects.filter(company=self.a).update(paid=True)
        cache.clear()
        m.Moderation.objects.filter(company=self.a).update(status="queued")
        cache.clear()
        self.assertEqual(self.route(external="mod-1").json()["reason"], "moderation_pending")
        refused = m.Call.objects.get(external_id="mod-1")
        self.assertEqual((refused.state, refused.end_reason), ("failed", "moderation_pending"))
        self.assertEqual(refused.session_token_hash, "")

    def test_incomplete_knowledge_base_is_refused(self):
        # Published knowledge is immutable in PostgreSQL (migration 0002), so the incomplete company is created that way.
        c = m.Company.objects.create(name="Неполная", status="active", ai_mode="leads_only")
        m.Moderation.objects.create(company=c, status="approved")
        m.Subscription.objects.create(company=c, period_end=timezone.now() + timedelta(days=30), paid=True, lines_total=2)
        fill_published(c, completeness=60)
        m.PhoneNumber.objects.create(company=c, e164="+996555100300", trunk_id="trunk-c", lines=1)
        self.assertEqual(self.route(dialed="+996555100300", trunk="trunk-c", external="kb-1").json()["reason"], "kb_incomplete")

    # --- TEL 09 lines -------------------------------------------------------------

    def test_line_limit_is_enforced_per_number_and_releases_after_end(self):
        self.number_a.lines = 1
        self.number_a.save(update_fields=["lines"])
        first = self.route(external="line-1").json()
        self.assertTrue(first["allowed"])
        second = self.route(external="line-2").json()
        self.assertEqual(second["reason"], "line_limit_number")
        self.assertEqual(self.event("line-1", "call.ended", 1, payload={"reason": "normal"}).status_code, 200)
        self.assertTrue(self.route(external="line-3").json()["allowed"])

    # --- TEL 10, TEL 11 signatures -----------------------------------------------

    def test_wrong_secret_unknown_key_revoked_key_and_old_timestamp_are_rejected(self):
        self.assertEqual(self.route(external="sig-1").status_code, 200)
        bad = self.post_signed("/api/v1/voice/route/", {"trunkId": TRUNK, "dialed": DIALED, "externalCallId": "sig-2"}, secret="wrong")
        self.assertEqual(bad.status_code, 403)
        unknown = self.post_signed("/api/v1/voice/route/", {"trunkId": TRUNK, "dialed": DIALED, "externalCallId": "sig-3"}, key_id="gw-9", secret="x")
        self.assertEqual(unknown.status_code, 403)
        old = self.post_signed("/api/v1/voice/route/", {"trunkId": TRUNK, "dialed": DIALED, "externalCallId": "sig-4"}, ts=int(time.time()) - 3600)
        self.assertEqual(old.status_code, 403)
        m.ServiceCredential.objects.filter(key_id="gw-1").update(revoked_at=timezone.now())
        revoked = self.route(external="sig-5")
        self.assertEqual(revoked.status_code, 403)

    def test_body_changed_after_signing_is_rejected(self):
        body = json.dumps({"trunkId": TRUNK, "dialed": DIALED, "externalCallId": "tamper-1"}).encode()
        stamp = str(int(time.time()))
        signature = sign_service_request(KEYS["gw-1"], stamp, "POST", "/api/v1/voice/route/", body)
        tampered = body.replace(b"tamper-1", b"tamper-2")
        response = self.client.post(
            "/api/v1/voice/route/", tampered, content_type="application/json",
            HTTP_X_SERVICE_KEY_ID="gw-1", HTTP_X_SERVICE_TIMESTAMP=stamp, HTTP_X_SERVICE_SIGNATURE=signature,
        )
        self.assertEqual(response.status_code, 403)

    # --- TEL 12, TEL 13, TEL 14 events -------------------------------------------

    def test_duplicate_event_is_acknowledged_once_and_changed_body_with_same_id_is_rejected(self):
        self.route(external="dup-1")
        when = timezone.now()  # identical bytes for the retry, as a gateway resend would be
        first = self.event("dup-1", "call.connecting", 1, event_id="evt-same", occurred=when)
        again = self.event("dup-1", "call.connecting", 1, event_id="evt-same", occurred=when)
        self.assertEqual(first.json()["result"], "applied")
        self.assertEqual(again.json()["result"], "duplicate")
        changed = self.event("dup-1", "call.active", 2, event_id="evt-same")
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.json()["reason"], "event_id_reused")

    def test_stale_event_never_moves_an_ended_call_back_to_active(self):
        self.route(external="stale-1")
        t0 = timezone.now()
        self.event("stale-1", "call.connecting", 1)
        self.event("stale-1", "call.active", 2, occurred=t0 + timedelta(seconds=5))
        self.event("stale-1", "call.ended", 4, occurred=t0 + timedelta(seconds=40), payload={"reason": "client"})
        late = self.event("stale-1", "call.active", 3, occurred=t0 + timedelta(seconds=6))
        self.assertEqual(late.json()["result"], "stale")
        call = m.Call.objects.get(external_id="stale-1")
        self.assertEqual(call.state, "ended")

    def test_billing_uses_real_connect_and_end_times_rounded_once_up_to_15_seconds(self):
        self.route(external="bill-1")
        t0 = timezone.now()
        self.event("bill-1", "call.active", 1, occurred=t0)
        self.event("bill-1", "call.ended", 2, occurred=t0 + timedelta(seconds=31), payload={"reason": "client", "outcome": "lead_created"})
        self.event("bill-1", "call.ended", 3, occurred=t0 + timedelta(seconds=90), payload={"reason": "provider"})
        call = m.Call.objects.get(external_id="bill-1")
        self.assertEqual(call.duration_s, 31)
        self.assertEqual(call.billed_seconds, 45)
        self.assertEqual(call.outcome, "lead_created")
        self.assertEqual(call.state, "ended")

    def test_unanswered_call_bills_zero(self):
        self.route(external="miss-1")
        self.event("miss-1", "call.ended", 1, payload={"reason": "normal"})
        call = m.Call.objects.get(external_id="miss-1")
        self.assertEqual((call.duration_s, call.billed_seconds), (0, 0))

    def test_event_for_unknown_call_is_retryable_and_cannot_touch_another_company(self):
        response = self.event("no-such-call", "call.active", 1, company=self.b)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(response.json()["reason"], "unknown_call")
        self.route(external="tenant-1")
        spoofed = self.event("tenant-1", "call.ended", 1, company=self.b, payload={"reason": "normal"})
        self.assertEqual(spoofed.status_code, 503)
        self.assertEqual(m.Call.objects.get(external_id="tenant-1").state, "received")

    def test_unsupported_schema_and_naive_time_are_rejected(self):
        self.route(external="schema-1")
        body = {"schemaVersion": 1, "eventId": "x", "companyId": str(self.a.pk), "externalCallId": "schema-1", "kind": "call.active", "sequence": 1, "occurredAt": timezone.now().isoformat()}
        self.assertEqual(self.post_signed("/api/v1/voice/events/", body).status_code, 400)
        body.update(schemaVersion=2, occurredAt="2026-11-29T10:00:00")
        self.assertEqual(self.post_signed("/api/v1/voice/events/", body).status_code, 400)

    # --- TEL 20 lifecycle: lost gateway ---------------------------------------------

    def test_lease_sweeper_closes_calls_of_a_lost_gateway_and_frees_lines(self):
        self.number_a.lines = 1
        self.number_a.save(update_fields=["lines"])
        self.route(external="lost-1")
        m.Call.objects.filter(external_id="lost-1").update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(expire_stale_calls(), 1)
        call = m.Call.objects.get(external_id="lost-1")
        self.assertEqual((call.state, call.end_reason), ("failed", "gateway_lost"))
        self.assertTrue(self.route(external="after-lost").json()["allowed"])

    # --- TEL 10 session binding and TEL 02 turn through the shared orchestrator ---

    def test_turn_requires_the_session_token_of_this_call(self):
        first = self.route(external="sess-1").json()
        second = self.route(external="sess-2").json()
        url = f"/api/v1/voice/calls/{first['callId']}/turns/"
        turn = {"message": "Сколько стоит замена масла?", "turnId": "voice-turn-0001"}
        no_token = self.post_signed(url, turn)
        self.assertEqual(no_token.status_code, 403)
        other_token = self.post_signed(url, turn, headers={"HTTP_X_CALL_SESSION": second["sessionToken"]})
        self.assertEqual(other_token.status_code, 403)

    def test_voice_turn_uses_the_shared_orchestrator_and_saves_a_call_lead(self):
        routed = self.route(external="turn-1").json()
        url = f"/api/v1/voice/calls/{routed['callId']}/turns/"
        headers = {"HTTP_X_CALL_SESSION": routed["sessionToken"]}
        price = self.post_signed(url, {"message": "Сколько стоит замена масла?", "turnId": "voice-turn-0002"}, headers=headers)
        self.assertEqual(price.status_code, 200, price.content)
        self.assertRegex(price.json()["text"], r"1\s?500")
        self.assertEqual(price.json()["tools"], ["get_service"])
        step = self.post_signed(url, {"message": "Меня зовут Азамат, телефон +996 555 000 302, хочу записаться", "turnId": "voice-turn-0003"}, headers=headers)
        self.assertEqual(step.status_code, 200, step.content)
        lead = m.Lead.objects.get(company=self.a)
        self.assertEqual(lead.source, "call")
        self.assertEqual(lead.contact.phone, "+996555000302")
        call = m.Call.objects.get(pk=routed["callId"])
        self.assertEqual(call.conversation.channel, "phone")
        self.assertEqual(m.Message.objects.filter(conversation=call.conversation, author="ai").count(), 2)
        repeat = self.post_signed(url, {"message": "Меня зовут Азамат, телефон +996 555 000 302, хочу записаться", "turnId": "voice-turn-0003"}, headers=headers)
        self.assertTrue(repeat.json()["replayed"])
        self.assertEqual(m.Lead.objects.filter(company=self.a).count(), 1)

    def test_voice_turn_is_refused_after_the_call_ended(self):
        routed = self.route(external="done-1").json()
        self.event("done-1", "call.ended", 1, payload={"reason": "client"})
        response = self.post_signed(
            f"/api/v1/voice/calls/{routed['callId']}/turns/",
            {"message": "Здравствуйте", "turnId": "voice-turn-0004"},
            headers={"HTTP_X_CALL_SESSION": routed["sessionToken"]},
        )
        self.assertIn(response.status_code, (403, 409))
        self.assertFalse(m.Message.objects.filter(company=self.a, author="ai").exists())

    def test_gateway_request_cannot_read_another_company_call_by_id(self):
        routed = self.route(external="b-owned-1").json()
        other_company_token = self.route(external="b-owned-2", dialed="+996555100200", trunk="trunk-b").json()
        response = self.post_signed(
            f"/api/v1/voice/calls/{routed['callId']}/turns/",
            {"message": "Привет", "turnId": "voice-turn-0005"},
            headers={"HTTP_X_CALL_SESSION": other_company_token["sessionToken"]},
        )
        self.assertEqual(response.status_code, 403)


class BeatScheduleTests(TestCase):
    def test_every_scheduled_task_exists(self):
        # A beat entry without a task fails silently on every tick; catch it here.
        import importlib
        from django.conf import settings
        for name, entry in settings.CELERY_BEAT_SCHEDULE.items():
            module_name, _, func = entry["task"].rpartition(".")
            module = importlib.import_module(module_name)
            self.assertTrue(callable(getattr(module, func, None)), f"beat task missing: {entry['task']}")
