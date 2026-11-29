"""End-to-end contract: the voice gateway package talks to the real Django voice API with signed requests.
Speech and media are test adapters; no real phone call is simulated as PASS."""

import json
from datetime import timedelta
from unittest.mock import patch

from django.test import Client, TestCase, override_settings
from django.utils import timezone

from voice_gateway.adapters import TestSpeech
from voice_gateway.client import GatewayClient
from voice_gateway.outbox import Outbox
from voice_gateway.runtime import CallRun

from . import models as m
from .test_telephony import DIALED, KEYS, TRUNK, fill_published


def django_transport(test_client):
    def transport(method, path, headers, raw):
        meta = {}
        for name, value in headers.items():
            if name.lower() == "content-type":
                continue
            meta["HTTP_" + name.upper().replace("-", "_")] = value
        response = test_client.post(path, raw, content_type="application/json", **meta)
        body = json.loads(response.content or b"{}")
        return response.status_code, body
    return transport


@override_settings(VOICE_SERVICE_KEYS=KEYS, AI_OFFLINE_TEST_MODE=True, AI_PRIMARY_PROVIDER="offline_test", AI_FALLBACK_PROVIDER="")
class VoiceGatewayContractTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.company = m.Company.objects.create(name="Гейт", status="active", ai_mode="leads_only")
        m.ServiceCredential.objects.create(key_id="gw-1")
        m.Moderation.objects.create(company=self.company, status="approved")
        m.Subscription.objects.create(company=self.company, period_end=timezone.now() + timedelta(days=30), paid=True, lines_total=2)
        fill_published(self.company)
        m.Service.objects.create(company=self.company, name="Замена масла", price_type="exact", price_min=150000, currency="KGS")
        m.PhoneNumber.objects.create(company=self.company, e164=DIALED, trunk_id=TRUNK, lines=2)
        self.client_http = Client()
        self.gateway = GatewayClient("http://testserver", "gw-1", KEYS["gw-1"], transport=django_transport(self.client_http))

    def run_call(self, external, lines):
        speech = TestSpeech(lines)
        run = CallRun(self.gateway, Outbox(), speech, TRUNK, DIALED, "", external)
        result = run.run()
        return run, result, speech

    def test_full_call_books_a_lead_through_the_shared_orchestrator(self):
        run, result, speech = self.run_call("gw-call-1", [
            "Сколько стоит замена масла?",
            "Меня зовут Азамат, телефон +996 555 000 302, хочу записаться",
        ])
        self.assertEqual(result["status"], "ended", result)
        self.assertEqual(result["turns"], 2)
        self.assertRegex(speech.spoken[1], r"1\s?500")
        call = m.Call.objects.get(external_id="gw-call-1")
        self.assertEqual((call.state, call.end_reason), ("ended", "client"))
        self.assertEqual(call.outcome, "lead_created")
        self.assertEqual(m.Lead.objects.get(company=self.company).source, "call")
        self.assertEqual(m.CallEvent.objects.filter(call=call).count(), 3)  # connecting, active, ended

    def test_refused_call_gets_no_knowledge_and_no_lead(self):
        m.Company.objects.filter(pk=self.company.pk).update(ai_mode="off")
        from django.core.cache import cache
        cache.clear()
        run, result, speech = self.run_call("gw-call-2", ["Здравствуйте"])
        self.assertEqual(result, {"status": "refused", "reason": "ai_off"})
        self.assertEqual(speech.spoken, [])
        self.assertFalse(m.Lead.objects.exists())

    def test_ai_outage_mid_call_marks_the_call_failed_without_a_fake_success(self):
        with override_settings(AI_OFFLINE_TEST_MODE=False, AI_PRIMARY_PROVIDER="anthropic", ANTHROPIC_API_KEY=""):
            run, result, speech = self.run_call("gw-call-3", ["Сколько стоит замена масла?"])
        self.assertEqual(result["status"], "failed")
        call = m.Call.objects.get(external_id="gw-call-3")
        self.assertEqual(call.state, "failed")
        self.assertFalse(m.Lead.objects.exists())
