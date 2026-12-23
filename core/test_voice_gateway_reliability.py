"""Gateway reliability (TEL 12, TEL 13, TEL 17, TEL 20) against the real Django voice API, plus an HTTP
transfer run with the test telephony double. Nothing here is a real phone call."""

import os
import tempfile
from datetime import timedelta
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from voice_gateway.adapters import TestMedia, TestSpeech, TestTelephony
from voice_gateway.client import GatewayClient, GatewayError
from voice_gateway.outbox import Outbox, flush
from voice_gateway.runtime import CallRun, reconcile

from . import models as m
from .llm import LlmResult, ToolCall
from .test_telephony import DIALED, KEYS, TRUNK, fill_published
from .test_voice_gateway import django_transport
from .test_voice_transfer import Scripted


class FakeClock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


def flaky(inner, failures, paths=("/api/v1/voice/events/",)):
    """Simulates a temporary outage of Django for the first `failures` posts to the given paths."""
    state = {"left": failures, "calls": 0}

    def transport(method, path, headers, raw):
        state["calls"] += 1
        if path in paths and state["left"] > 0:
            state["left"] -= 1
            raise ConnectionError("api temporarily unavailable")
        return inner(method, path, headers, raw)

    return transport, state


@override_settings(VOICE_SERVICE_KEYS=KEYS, AI_OFFLINE_TEST_MODE=True, AI_PRIMARY_PROVIDER="offline_test", AI_FALLBACK_PROVIDER="", VOICE_TRANSFER_TIMEOUT_S=20)
class GatewayReliabilityTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.company = m.Company.objects.create(name="Надёжность", status="active", ai_mode="leads_only")
        m.ServiceCredential.objects.create(key_id="gw-1")
        m.Moderation.objects.create(company=self.company, status="approved")
        m.Subscription.objects.create(company=self.company, period_end=timezone.now() + timedelta(days=30), paid=True, lines_total=4)
        fill_published(self.company)
        m.Service.objects.create(company=self.company, name="Замена масла", price_type="exact", price_min=150000, currency="KGS")
        self.branch = m.Branch.objects.create(company=self.company, name="Центр")
        self.number = m.PhoneNumber.objects.create(company=self.company, e164=DIALED, trunk_id=TRUNK, lines=4, branch=self.branch)
        self.staff = m.Staff.objects.create(company=self.company, name="Айгуль", transfer_phone="+996700111222", branch=self.branch)
        self.http = Client()
        self.inner = django_transport(self.http)

    def gateway(self, transport=None):
        return GatewayClient("http://testserver", "gw-1", KEYS["gw-1"], transport=transport or self.inner)

    # --- TEL 12: durable delivery and backoff ----------------------------------------

    def test_events_survive_a_django_outage_and_arrive_once_in_order(self):
        clock = FakeClock()
        transport, state = flaky(self.inner, failures=3)
        outbox = Outbox(clock=clock)
        run = CallRun(self.gateway(transport), outbox, TestSpeech(["Сколько стоит замена масла?"]), TRUNK, DIALED, "", "rel-1")
        result = run.run()
        self.assertEqual(result["status"], "ended")
        self.assertGreater(outbox.counts().get("pending", 0), 0)  # nothing acknowledged yet
        self.assertFalse(m.Call.objects.filter(external_id="rel-1", state="ended").exists())
        for _ in range(10):  # each round moves past the backoff window of the failed message
            clock.now += 300
            flush(outbox, self.gateway(transport))
            if outbox.counts().get("pending", 0) == 0:
                break
        self.assertEqual(outbox.counts(), {"delivered": 3})
        call = m.Call.objects.get(external_id="rel-1")
        self.assertEqual(call.state, "ended")
        self.assertEqual(list(m.CallEvent.objects.filter(call=call).order_by("sequence").values_list("sequence", "result")),
                         [(1, "applied"), (2, "applied"), (3, "applied")])

    def test_outbox_survives_a_gateway_restart(self):
        clock = FakeClock()
        directory = tempfile.mkdtemp()
        path = os.path.join(directory, "outbox.sqlite3")
        transport, _ = flaky(self.inner, failures=10)
        first = Outbox(path, clock=clock)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        run = CallRun(self.gateway(transport), first, TestSpeech([]), TRUNK, DIALED, "", "rel-2")
        run.route = self.gateway(self.inner).route(TRUNK, DIALED, "", "rel-2")  # call is registered
        run.company_id = run.route["companyId"]
        run._event("call.connecting")  # sent into the outage: stays in the outbox
        first.db.close()
        restarted = Outbox(path, clock=clock)  # a new process reads the same file
        self.assertEqual(restarted.counts().get("pending", 0), 1)
        clock.now += 300
        self.assertEqual(flush(restarted, self.gateway(self.inner))["delivered"], 1)
        self.assertEqual(m.Call.objects.get(external_id="rel-2").state, "connecting")

    def test_lost_acknowledgement_is_resent_and_django_answers_duplicate(self):
        outbox = Outbox()
        client = self.gateway()
        routed = client.route(TRUNK, DIALED, "", "rel-3")
        body = client.canonical({
            "schemaVersion": 2, "eventId": "rel-3:1", "companyId": routed["companyId"], "externalCallId": "rel-3",
            "kind": "call.connecting", "sequence": 1, "occurredAt": timezone.now().isoformat(), "payload": {},
        })
        outbox.put("rel-3:1:event", "rel-3", 1, "/api/v1/voice/events/", body)
        # Django applies it, but the acknowledgement is lost: the gateway still thinks it is pending.
        status, _ = client.send_raw("/api/v1/voice/events/", body)
        self.assertEqual(status, 200)
        flush(outbox, client)  # resend with a new signature
        self.assertEqual(outbox.counts(), {"delivered": 1})
        self.assertEqual(m.CallEvent.objects.filter(event_id="rel-3:1").count(), 1)

    def test_rejected_message_is_kept_as_dead_for_diagnosis_not_retried_forever(self):
        outbox = Outbox()
        wrong = GatewayClient("http://testserver", "gw-1", "not-the-secret", transport=self.inner)
        outbox.put("bad:1:event", "bad", 1, "/api/v1/voice/events/", b"{}")
        summary = flush(outbox, wrong)
        self.assertEqual(summary["dead"], 1)
        self.assertEqual(outbox.counts(), {"dead": 1})

    # --- TEL 20: reconciliation after a gateway restart ---------------------------------

    def test_reconcile_keeps_live_calls_and_closes_calls_whose_media_is_gone(self):
        client = self.gateway()
        live = client.route(TRUNK, DIALED, "", "rec-live")
        gone = client.route(TRUNK, DIALED, "", "rec-gone")
        for external in ("rec-live", "rec-gone"):
            m.Call.objects.filter(external_id=external).update(state="active")
        outbox = Outbox()
        decisions = reconcile(client, outbox, TestMedia(alive={"rec-live"}), TRUNK)
        self.assertEqual(decisions, {"rec-live": "reattach_required", "rec-gone": "closed"})
        self.assertEqual(m.Call.objects.get(pk=live["callId"]).state, "active")  # kept, not closed by a restart
        gone_call = m.Call.objects.get(pk=gone["callId"])
        self.assertEqual((gone_call.state, gone_call.end_reason), ("failed", "gateway_restart_media_gone"))

    def test_reconcile_only_reports_calls_of_the_given_trunk(self):
        other = m.PhoneNumber.objects.create(company=self.company, e164="+996555100900", trunk_id="other-trunk", lines=1)
        m.Call.objects.create(company=self.company, number=other, external_id="other-1", trunk_id="other-trunk", state="active")
        rows = self.gateway().post("/api/v1/voice/reconcile/", {"trunkId": TRUNK})["calls"]
        self.assertNotIn("other-1", [r["externalCallId"] for r in rows])

    # --- TEL 15–18 over HTTP with the telephony double -------------------------------

    def run_with_model(self, run, steps):
        with patch("core.assistant.get_providers", return_value=[Scripted(*steps)]):
            return run.run()

    def transfer_steps(self):
        return [
            LlmResult("", [ToolCall("t1", "transfer_to_human", {"reason": "администратор", "phone": "+996999000000"})], 1, 1, "test-model", "anthropic"),
            LlmResult("Перевожу вас на сотрудника.", [], 1, 1, "test-model", "anthropic"),
        ]

    def test_no_answer_transfer_over_http_speaks_only_the_saved_callback(self):
        speech = TestSpeech(["Соедините с администратором"])
        telephony = TestTelephony(outcomes=["no_answer"])
        run = CallRun(self.gateway(), Outbox(), speech, TRUNK, DIALED, "+996555000777", "tr-http-1", telephony=telephony)
        result = self.run_with_model(run, self.transfer_steps())
        self.assertEqual(result["status"], "ended")
        self.assertEqual(telephony.dialed, ["+996700111222"])  # the server's target, not the number the model named
        self.assertTrue(any("Заявка №" in line for line in speech.spoken), speech.spoken)
        lead = m.Lead.objects.get(company=self.company)
        self.assertEqual((lead.source, lead.type), ("call", "callback"))
        attempt = m.CallTransfer.objects.get(call__external_id="tr-http-1")
        self.assertEqual((attempt.status, attempt.lead_id), ("no_answer", lead.pk))

    def test_answered_transfer_ends_the_call_on_the_staff_leg(self):
        speech = TestSpeech(["Соедините с администратором"])
        telephony = TestTelephony(outcomes=["answered"], end_by="staff")
        run = CallRun(self.gateway(), Outbox(), speech, TRUNK, DIALED, "+996555000777", "tr-http-2", telephony=telephony)
        result = self.run_with_model(run, self.transfer_steps())
        self.assertEqual(result["status"], "transferred")
        call = m.Call.objects.get(external_id="tr-http-2")
        self.assertEqual((call.state, call.end_reason, call.outcome), ("ended", "staff", "transferred"))
        self.assertEqual(m.CallTransfer.objects.get(call=call).status, "answered")
        self.assertFalse(m.Lead.objects.exists())
        # An explicit request is served by the server rule, and the AI says nothing after connection.
        self.assertEqual(speech.spoken[-1], "Соединяю с сотрудником, оставайтесь на линии.")
