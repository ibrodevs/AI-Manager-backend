"""TEL 15–18 on the server: target from settings, one open attempt per call, honest result, callback saved first."""

from datetime import timedelta
from unittest.mock import patch

from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from . import models as m
from .llm import LlmResult, ToolCall
from .telephony import request_transfer
from .test_telephony import DIALED, KEYS, TRUNK, fill_published
from .test_voice_gateway import django_transport
from django.test import Client
from voice_gateway.client import GatewayClient

STAFF_PHONE = "+996700111222"


class Scripted:
    name = "anthropic"
    model = "test-model"

    def __init__(self, *steps):
        self.steps = list(steps)

    def complete(self, system, messages, tools, max_tokens, knowledge=None):
        return self.steps.pop(0)


@override_settings(VOICE_SERVICE_KEYS=KEYS, AI_OFFLINE_TEST_MODE=True, AI_PRIMARY_PROVIDER="offline_test", AI_FALLBACK_PROVIDER="", VOICE_TRANSFER_TIMEOUT_S=20)
class VoiceTransferTests(TestCase):
    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.company = m.Company.objects.create(name="Перевод", status="active", ai_mode="leads_only")
        m.Moderation.objects.create(company=self.company, status="approved")
        m.Subscription.objects.create(company=self.company, period_end=timezone.now() + timedelta(days=30), paid=True, lines_total=2)
        fill_published(self.company)
        m.ServiceCredential.objects.create(key_id="gw-1")
        self.branch = m.Branch.objects.create(company=self.company, name="Центр")
        self.number = m.PhoneNumber.objects.create(company=self.company, e164=DIALED, trunk_id=TRUNK, lines=2, branch=self.branch)
        self.staff = m.Staff.objects.create(company=self.company, name="Айгуль", transfer_phone=STAFF_PHONE, branch=self.branch)
        self.http = Client()
        self.gateway = GatewayClient("http://testserver", "gw-1", KEYS["gw-1"], transport=django_transport(self.http))

    def start_call(self, external, caller="+996555000777"):
        routed = self.gateway.route(TRUNK, DIALED, caller, external)
        self.assertTrue(routed["allowed"], routed)
        return routed

    def ask_transfer(self, routed, text, llm_args):
        """One caller turn in which the model asks to transfer and tries to name a number."""
        steps = Scripted(
            LlmResult("", [ToolCall("t1", "transfer_to_human", llm_args)], 1, 1, "test-model", "anthropic"),
            LlmResult("Перевожу вас на сотрудника.", [], 1, 1, "test-model", "anthropic"),
        )
        with patch("core.assistant.get_providers", return_value=[steps]):
            return self.gateway.turn(routed["callId"], routed["sessionToken"], text, f"turn-{text[:6]}-{timezone.now().timestamp()}")

    # --- TEL 15 -------------------------------------------------------------

    def test_target_comes_from_server_settings_not_from_the_model(self):
        routed = self.start_call("tr-1")
        reply = self.ask_transfer(routed, "Соедините с администратором", {"reason": "жалоба", "target": "+996999000000", "phone": "+996999000000"})
        self.assertEqual(reply["transfer"]["targetE164"], STAFF_PHONE)
        self.assertNotIn("+996999000000", str(reply["transfer"]))
        self.assertEqual(reply["tools"], ["transfer_to_human"])

    def test_no_configured_target_means_no_transfer(self):
        m.Staff.objects.filter(company=self.company).update(transfer_phone="")
        routed = self.start_call("tr-2")
        reply = self.ask_transfer(routed, "Соедините с администратором", {"reason": "вопрос"})
        self.assertIsNone(reply.get("transfer"))
        self.assertFalse(m.CallTransfer.objects.exists())

    # --- TEL 17 one attempt, TEL 16 record -------------------------------------

    def test_one_open_attempt_per_call_even_when_requested_twice(self):
        routed = self.start_call("tr-3")
        call = m.Call.objects.get(pk=routed["callId"])
        first = request_transfer(call.conversation or self._conv(call), call)
        second = request_transfer(call.conversation or self._conv(call), call)
        self.assertEqual(first["transfer"]["transferId"], second["transfer"]["transferId"])
        self.assertEqual(m.CallTransfer.objects.filter(call=call).count(), 1)

    def test_database_refuses_a_second_open_attempt(self):
        routed = self.start_call("tr-4")
        call = m.Call.objects.get(pk=routed["callId"])
        m.CallTransfer.objects.create(company=self.company, call=call, target_e164=STAFF_PHONE, status="requested")
        with self.assertRaises(IntegrityError), transaction.atomic():
            m.CallTransfer.objects.create(company=self.company, call=call, target_e164=STAFF_PHONE, status="dialing")

    def _conv(self, call):
        conv = m.Conversation.objects.create(company=self.company, channel="phone", external_id=call.external_id)
        call.conversation = conv
        call.save(update_fields=["conversation"])
        return conv

    # --- TEL 16: answered -------------------------------------------------------

    def test_answered_transfer_is_recorded_and_call_stays_transferring_until_it_ends(self):
        routed = self.start_call("tr-5")
        reply = self.ask_transfer(routed, "Соедините", {"reason": "вопрос"})
        result = self.gateway.post(
            f"/api/v1/voice/calls/{routed['callId']}/transfer-result/",
            {"transferId": reply["transfer"]["transferId"], "result": "answered", "waitMs": 4000},
            call_session=routed["sessionToken"],
        )
        self.assertEqual(result["status"], "answered")
        attempt = m.CallTransfer.objects.get(pk=reply["transfer"]["transferId"])
        self.assertEqual((attempt.status, attempt.target_e164), ("answered", STAFF_PHONE))
        self.assertIsNotNone(attempt.answered_at)
        self.assertNotEqual(m.Call.objects.get(pk=routed["callId"]).state, "failed")  # the call stays open

    # --- TEL 17/18: no answer, busy, failed ---------------------------------------

    def test_no_answer_with_known_phone_saves_a_callback_lead_before_saying_so(self):
        routed = self.start_call("tr-6", caller="+996555000777")
        reply = self.ask_transfer(routed, "Соедините", {"reason": "вопрос"})
        result = self.gateway.post(
            f"/api/v1/voice/calls/{routed['callId']}/transfer-result/",
            {"transferId": reply["transfer"]["transferId"], "result": "no_answer", "waitMs": 20000},
            call_session=routed["sessionToken"],
        )
        lead = m.Lead.objects.get(company=self.company)
        self.assertEqual(lead.source, "call")
        self.assertEqual(lead.type, "callback")
        self.assertEqual(lead.number, result["leadNumber"])
        self.assertIn(f"Заявка №{lead.number} создана", result["message"])
        self.assertFalse(result["needsPhone"])
        self.assertEqual(m.CallTransfer.objects.get(pk=reply["transfer"]["transferId"]).lead, lead)

    def test_hidden_caller_id_asks_for_a_phone_and_creates_no_fake_contact(self):
        routed = self.start_call("tr-7", caller="")
        reply = self.ask_transfer(routed, "Соедините", {"reason": "вопрос"})
        result = self.gateway.post(
            f"/api/v1/voice/calls/{routed['callId']}/transfer-result/",
            {"transferId": reply["transfer"]["transferId"], "result": "busy", "waitMs": 0},
            call_session=routed["sessionToken"],
        )
        self.assertTrue(result["needsPhone"])
        self.assertIsNone(result["leadNumber"])
        self.assertNotIn("Заявка", result["message"])
        self.assertFalse(m.Lead.objects.filter(company=self.company).exists())
        self.assertFalse(m.Contact.objects.filter(company=self.company).exists())

    def test_failed_lead_save_is_not_reported_as_success(self):
        routed = self.start_call("tr-8", caller="+996555000777")
        reply = self.ask_transfer(routed, "Соедините", {"reason": "вопрос"})
        with patch("core.assistant._create_lead_from_dialog", side_effect=RuntimeError("db down")):
            with self.assertRaises(RuntimeError):
                self.gateway.post(
                    f"/api/v1/voice/calls/{routed['callId']}/transfer-result/",
                    {"transferId": reply["transfer"]["transferId"], "result": "no_answer", "waitMs": 0},
                    call_session=routed["sessionToken"],
                )
        attempt = m.CallTransfer.objects.get(pk=reply["transfer"]["transferId"])
        self.assertEqual(attempt.status, "requested")  # not saved as a result, so the gateway will retry
        self.assertFalse(m.Lead.objects.filter(company=self.company).exists())

    def test_repeated_result_is_a_replay_and_creates_no_second_lead(self):
        routed = self.start_call("tr-9", caller="+996555000777")
        reply = self.ask_transfer(routed, "Соедините", {"reason": "вопрос"})
        body = {"transferId": reply["transfer"]["transferId"], "result": "no_answer", "waitMs": 0}
        first = self.gateway.post(f"/api/v1/voice/calls/{routed['callId']}/transfer-result/", body, call_session=routed["sessionToken"])
        second = self.gateway.post(f"/api/v1/voice/calls/{routed['callId']}/transfer-result/", body, call_session=routed["sessionToken"])
        self.assertTrue(second["replayed"])
        self.assertEqual(m.Lead.objects.filter(company=self.company).count(), 1)
        self.assertEqual(first["leadNumber"], m.Lead.objects.get(company=self.company).number)

    def test_result_for_another_call_or_unknown_attempt_is_refused(self):
        routed = self.start_call("tr-10")
        other = self.start_call("tr-11")
        reply = self.ask_transfer(routed, "Соедините", {"reason": "вопрос"})
        from voice_gateway.client import GatewayError
        with self.assertRaises(GatewayError) as cross:
            self.gateway.post(
                f"/api/v1/voice/calls/{routed['callId']}/transfer-result/",
                {"transferId": reply["transfer"]["transferId"], "result": "answered", "waitMs": 0},
                call_session=other["sessionToken"],  # token of the other call
            )
        self.assertEqual(cross.exception.status, 403)
        with self.assertRaises(GatewayError) as unknown:
            self.gateway.post(
                f"/api/v1/voice/calls/{routed['callId']}/transfer-result/",
                {"transferId": "00000000-0000-4000-8000-000000000000", "result": "answered", "waitMs": 0},
                call_session=routed["sessionToken"],
            )
        self.assertEqual(unknown.exception.status, 400)
