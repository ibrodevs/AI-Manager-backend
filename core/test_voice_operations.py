"""Everything around a call: streaming turns, reports, transcript, fallback, recordings, summary and status."""

import json
import threading
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from . import models as m
from . import storage
from .assistant import _handoff_reason
from .auth import issue_session
from .llm import AnthropicProvider, LlmResult, LlmUnavailable, ToolCall
from . import test_telephony  # the class is not imported by name: its tests must not run twice
from .test_telephony import CALLER, KEYS, TRUNK
from .voice_calls import purge_recordings, summarize

OFFLINE = dict(VOICE_SERVICE_KEYS=KEYS, AI_OFFLINE_TEST_MODE=True, AI_PRIMARY_PROVIDER="offline_test", AI_FALLBACK_PROVIDER="")


class FakeStorage:
    """Objects in memory instead of S3: what was uploaded is what `measure` reads."""

    def __init__(self):
        self.objects, self.down = {}, False

    def _guard(self):
        if self.down:
            raise storage.StorageUnavailable("storage_unreachable")

    def presign_put(self, key, content_type):
        self._guard()
        return f"http://storage.internal/{key}?signed"

    def presign_get(self, key, content_type):
        self._guard()
        return f"https://media.example/{key}?signed={len(self.objects)}"

    def measure(self, key):
        import hashlib

        self._guard()
        if key not in self.objects:
            raise storage.StorageUnavailable("object_missing")
        return len(self.objects[key]), hashlib.sha256(self.objects[key]).hexdigest()

    def delete(self, key):
        self._guard()
        self.objects.pop(key, None)


class Streaming:
    """A model whose text arrives in pieces."""

    name = "anthropic"
    model = "test-model"

    def __init__(self, *rounds):
        self.rounds = list(rounds)

    def stream(self, system, messages, tools, max_tokens):
        pieces, calls = self.rounds.pop(0)
        for piece in pieces:
            if isinstance(piece, Exception):
                raise piece
            yield piece
        return LlmResult("".join(pieces).strip(), calls, 1, 1, self.model, self.name)


@override_settings(**OFFLINE)
class VoiceOperationsBase(TestCase):
    setUp = test_telephony.VoiceTelephonyTests.setUp
    post_signed = test_telephony.VoiceTelephonyTests.post_signed
    route = test_telephony.VoiceTelephonyTests.route
    event = test_telephony.VoiceTelephonyTests.event

    def start(self, external, **kwargs):
        routed = self.route(external=external, **kwargs).json()
        self.assertTrue(routed["allowed"], routed)
        self.event(external, "call.connecting", 1)
        self.event(external, "call.active", 2)
        return routed

    def action(self, routed, name, data=None):
        return self.post_signed(f"/api/v1/voice/calls/{routed['callId']}/{name}/", data or {},
                                headers={"HTTP_X_CALL_SESSION": routed["sessionToken"]})

    def stream(self, routed, text, turn_id):
        response = self.action(routed, "turns/stream", {"message": text, "turnId": turn_id})
        return [json.loads(line) for line in b"".join(response.streaming_content).splitlines()]

    def turn(self, routed, text, turn_id):
        lines = self.stream(routed, text, turn_id)
        self.assertEqual(lines[-1]["type"], "final", lines)
        return lines[-1]["reply"]

    def api(self, role, name, company=None, **params):
        company = company or self.a
        user, _ = get_user_model().objects.get_or_create(username=f"{role}-{company.pk}@example.com")
        m.Membership.objects.get_or_create(company=company, user=user, defaults={"role": role})
        return self.client.get(f"/api/v1/read/{name}/", params, HTTP_AUTHORIZATION=f"Bearer {issue_session(user, True)}",
                               HTTP_X_COMPANY_ID=str(company.pk))


class VoiceDialogueTests(VoiceOperationsBase):
    def test_streamed_sentences_are_a_prefix_of_the_saved_reply(self):
        routed = self.start("st-1")
        model = Streaming((["Мы работаем ", "каждый день. Приез", "жайте, когда удобно"], []))
        with patch("core.assistant.get_providers", return_value=[model]):
            lines = self.stream(routed, "Вы работаете?", "stream-turn-1")
        self.assertEqual([x["type"] for x in lines], ["say", "final"])
        self.assertEqual(lines[0]["text"], "Мы работаем каждый день.")
        self.assertEqual(lines[1]["remainder"], "Приезжайте, когда удобно")
        self.assertEqual(lines[1]["reply"]["text"], "Мы работаем каждый день. Приезжайте, когда удобно")

    def test_an_unverified_price_or_an_early_promise_is_never_streamed(self):
        routed = self.start("st-2")
        for turn, text in (("stream-price", "Полировка стоит 9000 сом. Приезжайте."), ("stream-promise", "Я уже создала заявку. Ждите звонка.")):
            with patch("core.assistant.get_providers", return_value=[Streaming(([text], []))]):
                lines = self.stream(routed, "Расскажите про полировку", turn)
            self.assertEqual([x["type"] for x in lines], ["final"], turn)
        self.assertNotIn("9000", m.Message.objects.get(external_id="turn:stream-price:ai").body)

    def test_backup_model_continues_after_a_broken_stream_without_losing_spoken_words(self):
        routed = self.start("st-3")
        chain = [Streaming((["Добрый день! ", "Сейчас рас", LlmUnavailable()], [])), Streaming((["Чем помочь?"], []))]
        with patch("core.assistant.get_providers", return_value=chain):
            lines = self.stream(routed, "Алло", "stream-turn-3")
        self.assertEqual(lines[0]["text"], "Добрый день!")
        self.assertEqual(lines[-1]["reply"]["text"], "Добрый день! Чем помочь?")
        self.assertEqual(lines[-1]["remainder"], "Чем помочь?")

    def test_failure_is_reported_as_an_error_line(self):
        routed = self.start("st-4")
        with override_settings(AI_OFFLINE_TEST_MODE=False, AI_PRIMARY_PROVIDER="anthropic", ANTHROPIC_API_KEY=""):
            lines = self.stream(routed, "Алло", "stream-turn-4")
        self.assertEqual((lines[-1]["type"], lines[-1]["status"], lines[-1]["body"]["reason"]), ("error", 503, "no_key"))

    def test_caller_number_is_used_for_the_lead_and_hidden_number_is_asked_for(self):
        routed = self.start("ph-1")
        reply = self.turn(routed, "Меня зовут Азамат, запишите меня на субботу", "phone-turn-1")
        lead = m.Lead.objects.get(pk=reply["lead"]["id"])
        self.assertEqual((lead.contact.phone, str(lead.source_id)), (CALLER, routed["callId"]))
        hidden = self.start("ph-2", caller="")
        reply = self.turn(hidden, "Меня зовут Азамат, запишите меня на субботу", "phone-turn-2")
        self.assertIsNone(reply["lead"])
        self.assertEqual(m.Lead.objects.count(), 1)

    def test_dictated_domestic_numbers_become_international(self):
        from .assistant import _international

        self.assertEqual([_international(x, "Asia/Bishkek") for x in ("0555 123 456", "996555123456", "+996 555 123 456")],
                         ["+996555123456", "+996555123456", "+996 555 123 456"])
        self.assertEqual(_international("8 (701) 123-45-67", "Asia/Almaty"), "+77011234567")
        self.assertEqual(_international("12345", "Asia/Bishkek"), "12345")  # refused later by the common check

    def test_request_for_a_person_and_stop_topics_do_not_depend_on_the_model(self):
        snapshot = {"fields": {"stop.topics": ["Медицинские рекомендации", "Политика"]}}
        for text in ("Соедините с администратором", "Переключите на человека, пожалуйста", "Мне нужен оператор", "Оператор менен сүйлөшөм",
                     "Дайте медицинские рекомендации по давлению", "Что думаете про политику?"):
            self.assertTrue(_handoff_reason(text, snapshot), text)
        for text in ("Хочу записаться к врачу", "10 адам менен келем", "Сколько стоит замена масла?", "Какие у вас рекомендации по маслу?",
                     "Мне не нужен оператор"):
            self.assertIsNone(_handoff_reason(text, snapshot), text)

    def test_handoff_without_staff_saves_a_callback_before_promising_it(self):
        routed = self.start("ho-1")
        reply = self.turn(routed, "Соедините с администратором", "handoff-turn-1")
        lead = m.Lead.objects.get()
        self.assertIn(f"Заявка №{lead.number}", reply["text"])
        self.assertEqual((lead.priority, reply["engine"], reply["transfer"]), ("urgent", "rules", None))

    def test_company_languages_reach_the_model(self):
        from .assistant import _instructions

        both = _instructions("A", "Asia/Bishkek", {"fields": {"style.languages": ["ru", "ky"]}}, "", "voice", True, True)
        self.assertIn("кыргызский", both)
        self.assertIn('phone="caller"', both)
        self.assertIn("Язык ответов: русский", _instructions("A", "Asia/Bishkek", {}, "", "chat", False, False))

    def test_greeting_always_discloses_ai_and_recording(self):
        with override_settings(AUDIO_STORAGE_ENABLED=True):
            self.assertRegex(self.route(external="gr-1").json()["greeting"], "записывается.*виртуальный помощник")

    def test_people_only_mode_and_spent_minutes_refuse_the_ai(self):
        from django.core.cache import cache

        m.Company.objects.filter(pk=self.a.pk).update(ai_mode="all_human")
        self.assertEqual(self.route(external="ad-1").json()["reason"], "all_human")
        m.Company.objects.filter(pk=self.a.pk).update(ai_mode="on")
        m.Subscription.objects.filter(company=self.a).update(minutes_total=1)
        m.Call.objects.create(company=self.a, caller=CALLER, external_id="old", state="ended", billed_seconds=60)
        cache.clear()
        self.assertEqual(self.route(external="ad-2").json()["reason"], "minutes_exhausted")
        self.assertEqual(m.Call.objects.get(external_id="ad-2").outcome, "missed")


class VoiceAfterCallTests(VoiceOperationsBase):
    def finished_call(self, external="fin-1"):
        routed = self.start(external)
        self.turn(routed, "Сколько стоит замена масла?", f"{external}-turn-1")
        self.turn(routed, "Меня зовут Азамат, запишите меня", f"{external}-turn-2")
        report = {"items": [
            {"type": "line", "id": f"{external}:g", "speaker": "ai", "text": "Здравствуйте!", "startMs": 0, "endMs": 900},
            {"type": "turn", "turnId": f"{external}-turn-1", "caller": {"startMs": 1500, "endMs": 2500},
             "ai": {"startMs": 3100, "endMs": 4000, "interrupted": True, "spokenText": "Замена масла…"},
             "timing": {"responseMs": 600, "bargeInStopMs": 120}},
            {"type": "turn", "turnId": f"{external}-turn-2", "caller": {"startMs": 4000, "endMs": 5000},
             "ai": {"startMs": 5800, "endMs": 7000, "interrupted": False, "spokenText": ""}, "timing": {"responseMs": 800}},
            {"type": "usage", "usage": {"sttSeconds": 3, "ttsCharacters": 90, "secret": 5}, "providers": {"stt": "test:tones"}},
        ]}
        self.assertEqual(self.action(routed, "report", report).json(), {"applied": 4})
        self.assertEqual(self.action(routed, "report", report).status_code, 200)  # lost acknowledgement
        self.event(external, "call.ended", 9, payload={"reason": "client", "outcome": "no_result"})
        return routed, m.Call.objects.get(external_id=external)

    def test_card_is_built_from_saved_rows(self):
        routed, call = self.finished_call()
        self.assertEqual([(t["speaker"], t["text"]) for t in call.turns][:3],
                         [("ai", "Здравствуйте!"), ("caller", "Сколько стоит замена масла?"), ("ai", "Замена масла…")])
        self.assertEqual((len(call.turns), call.turns[2]["latencyMs"], call.turns[2]["interrupted"]), (5, 600, True))
        self.assertEqual((call.outcome, call.type, call.kb_version), ("lead_created", "booking", 1))
        self.assertEqual(call.contact.phone, CALLER)
        self.assertEqual([x["name"] for x in call.tool_calls], ["get_service", "create_lead"])
        self.assertNotIn(CALLER, json.dumps(call.tool_calls))
        self.assertEqual(call.metrics["timing"]["responseMs"], {"count": 2, "p50": 600, "p95": 800, "max": 800})
        self.assertEqual(call.metrics["usage"], {"sttSeconds": 3, "ttsCharacters": 90})
        card = self.api("owner", "getCall", id=str(call.pk)).json()
        self.assertEqual(card["leadIds"], [str(m.Lead.objects.get().pk)])
        self.assertFalse({"sessionTokenHash", "leaseExpiresAt"} & set(card))
        lead = self.api("owner", "getLead", id=card["leadIds"][0]).json()
        self.assertEqual(lead["call"]["id"], str(call.pk))

    def test_summary_is_made_once_and_survives_a_provider_failure(self):
        _, call = self.finished_call()
        self.assertEqual(call.postprocess_status, "pending")
        failing = type("Down", (), {"name": "anthropic", "complete": lambda *a, **k: (_ for _ in ()).throw(LlmUnavailable())})()
        good = type("Good", (), {"name": "anthropic", "complete": lambda *a, **k: LlmResult("Клиент записался.", [], 1, 1, "x", "anthropic")})()
        with patch("core.llm.get_providers", return_value=[failing]):
            self.assertEqual(summarize(self.a.pk, call.pk), "retry")
        with patch("core.llm.get_providers", return_value=[good]):
            self.assertEqual(summarize(self.a.pk, call.pk), "llm")
            self.assertEqual(summarize(self.a.pk, call.pk), "skipped")
        call.refresh_from_db()
        self.assertEqual((call.summary, call.summary_engine, call.postprocess_status), ("Клиент записался.", "llm", "done"))

    def test_without_a_model_the_summary_states_saved_facts_only(self):
        _, call = self.finished_call()
        self.assertEqual(summarize(self.a.pk, call.pk), "facts")
        call.refresh_from_db()
        self.assertIn(f"заявка №{m.Lead.objects.get().number}", call.summary)
        self.assertEqual(summarize(self.b.pk, call.pk), "skipped")  # another company's task cannot touch it

    def test_call_lost_by_the_gateway_still_gets_its_transcript(self):
        from .telephony import expire_stale_calls

        routed = self.start("lost-1")
        self.turn(routed, "Сколько стоит замена масла?", "lost-turn-1")
        m.Call.objects.filter(external_id="lost-1").update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(expire_stale_calls(), 1)
        call = m.Call.objects.get(external_id="lost-1")
        self.assertEqual((call.state, call.outcome, call.postprocess_status), ("failed", "dropped", "pending"))
        summarize(self.a.pk, call.pk)
        call.refresh_from_db()
        self.assertEqual(len(call.turns), 2)

    def test_heartbeat_keeps_the_line_and_cannot_revive_a_finished_call(self):
        routed = self.start("hb-1")
        m.Call.objects.filter(external_id="hb-1").update(lease_expires_at=timezone.now() + timedelta(seconds=5))
        self.assertTrue(self.action(routed, "heartbeat").json()["renewed"])
        self.assertGreater(m.Call.objects.get(external_id="hb-1").lease_expires_at, timezone.now() + timedelta(seconds=100))
        self.event("hb-1", "call.ended", 5)
        self.assertEqual(self.action(routed, "heartbeat").status_code, 403)
        self.assertIsNone(m.Call.objects.get(external_id="hb-1").lease_expires_at)

    def test_fallback_transfers_once_and_then_saves_a_callback(self):
        m.Staff.objects.create(company=self.a, name="Айгуль", transfer_phone="+996700111222")
        routed = self.start("fb-1")
        first = self.action(routed, "fallback", {"reason": "stt_unavailable"}).json()
        self.assertEqual(first["transfer"]["targetE164"], "+996700111222")
        self.action(routed, "transfer-result", {"transferId": first["transfer"]["transferId"], "result": "busy", "waitMs": 10})
        second = self.action(routed, "fallback", {"reason": "stt_unavailable"}).json()
        self.assertIsNone(second["transfer"])
        self.assertIn(f"№{second['leadNumber']}", second["message"])
        self.assertEqual(m.Lead.objects.count(), 1)
        self.assertFalse(m.CallTransfer.objects.filter(status__in=["requested", "dialing"]).exists())  # nobody waits for a dial
        self.assertEqual(self.action(routed, "fallback", {"reason": "whatever"}).status_code, 400)

    def test_repeated_transfer_result_repeats_the_saved_message(self):
        m.Staff.objects.create(company=self.a, name="Айгуль", transfer_phone="+996700111222")
        routed = self.start("tr-rep")
        transfer = self.turn(routed, "Соедините с администратором", "tr-rep-turn")["transfer"]
        body = {"transferId": transfer["transferId"], "result": "no_answer", "waitMs": 5}
        first, second = self.action(routed, "transfer-result", body).json(), self.action(routed, "transfer-result", body).json()
        self.assertEqual((first["message"], first["leadNumber"]), (second["message"], second["leadNumber"]))
        self.assertIn("№", second["message"])
        self.assertEqual(m.Lead.objects.count(), 1)

    def test_service_phrases_follow_the_caller(self):
        from .telephony import phrase, text_language

        self.assertEqual([text_language(t, ["ru", "ky"]) for t in ("Өтүнмө калтырам", "Запишите меня")], ["ky", "ru"])
        self.assertEqual((text_language("Салам", ["ky"]), text_language("Өтүнмө", ["ru"])), ("ky", "ru"))
        self.assertIn("№5", phrase("ky", "lead", number=5))

    def test_realtime_functions_use_the_same_rules_and_idempotency(self):
        routed = self.start("rt-1")
        context = self.action(routed, "context").json()
        self.assertIn("get_service", [t["name"] for t in context["tools"]])
        body = {"turnId": "rt-call-0001", "name": "create_lead", "args": {"type": "callback", "name": "Азамат", "phone": "caller"}}
        first, second = self.action(routed, "tools", body).json(), self.action(routed, "tools", body).json()
        self.assertEqual(first["result"]["leadId"], second["result"]["leadId"])
        self.assertEqual(m.Lead.objects.get().contact.phone, CALLER)
        refused = self.action(routed, "tools", {"turnId": "rt-call-0002", "name": "drop_database", "args": {}}).json()
        self.assertEqual(refused["result"]["error"], "unknown_tool")


@override_settings(AUDIO_STORAGE_ENABLED=True, **OFFLINE)
class VoiceRecordingTests(VoiceOperationsBase):
    def setUp(self):
        super().setUp()
        self.storage = FakeStorage()
        for name in ("presign_put", "presign_get", "measure", "delete"):
            patcher = patch(f"core.storage.{name}", getattr(self.storage, name))
            patcher.start()
            self.addCleanup(patcher.stop)

    def upload(self, external="rec-1", content=b"mp3-bytes", declared=None, company=None):
        import hashlib

        call = {"companyId": str((company or self.a).pk), "externalCallId": external}
        started = self.post_signed("/api/v1/voice/recordings/", {
            **call, "format": "audio/mpeg", "sizeBytes": len(content), "durationMs": 5000,
            "sha256": hashlib.sha256(declared or content).hexdigest()})
        if started.status_code != 200:
            return started
        if started.json()["uploadUrl"]:
            self.storage.objects[started.json()["uploadUrl"].split("internal/")[1].split("?")[0]] = content
        return self.post_signed("/api/v1/voice/recordings/complete/", call)

    def test_upload_view_and_access(self):
        routed = self.start("rec-1")
        self.event("rec-1", "call.ended", 5)
        self.assertEqual(self.upload().json()["status"], "ready")
        self.assertEqual(self.upload().json()["status"], "ready")  # a repeated upload changes nothing
        recording = m.CallRecording.objects.get()
        self.assertTrue(recording.object_key.startswith(f"{self.a.pk}/"))
        view = self.api("owner", "getCallRecording", id=routed["callId"]).json()
        self.assertTrue(view["url"].startswith("https://media.example/"))
        self.assertEqual(self.api("accountant", "getCallRecording", id=routed["callId"]).status_code, 403)
        self.assertEqual(self.api("staff", "getCallRecording", id=routed["callId"]).status_code, 404)
        self.assertEqual(self.api("owner", "getCallRecording", company=self.b, id=routed["callId"]).status_code, 404)
        member = m.Membership.objects.get(company=self.a, role="staff")
        m.Call.objects.filter(pk=routed["callId"]).update(assignee=member.user)
        self.assertEqual(self.api("staff", "getCallRecording", id=routed["callId"]).status_code, 200)

    def test_damaged_missing_and_foreign_uploads_are_not_accepted(self):
        self.start("rec-1")
        self.assertEqual(self.upload(declared=b"other").status_code, 400)
        self.assertEqual(m.CallRecording.objects.get().status, "failed")
        self.assertIsNotNone(m.CallRecording.objects.get().retention_until)  # the damaged object is purged too
        self.assertEqual(self.upload(company=self.b).json()["reason"], "unknown_call")
        self.assertEqual(self.post_signed("/api/v1/voice/recordings/", {"companyId": "x"}).status_code, 403)

    def test_storage_outage_is_retryable_and_disabled_storage_is_final(self):
        self.start("rec-1")
        self.storage.down = True
        self.assertEqual(self.upload().status_code, 503)
        self.storage.down = False
        self.assertEqual(self.upload().status_code, 200)
        self.storage.down = True
        view = self.api("owner", "getCallRecording", id=str(m.Call.objects.get().pk)).json()
        self.assertEqual((view["status"], view["url"]), ("unavailable", None))

    def test_retention_and_erasure_delete_the_audio(self):
        self.start("rec-1")
        self.upload()
        self.assertEqual(purge_recordings(self.a.pk), 0)
        m.CallRecording.objects.update(retention_until=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.api("owner", "getCallRecording", id=str(m.Call.objects.get().pk)).json()["url"], None)
        self.storage.down = True
        self.assertEqual(purge_recordings(self.a.pk), 0)
        self.assertEqual(m.CallRecording.objects.get().status, "ready")  # tried again later
        self.storage.down = False
        self.assertEqual(purge_recordings(self.a.pk), 1)
        self.assertEqual((m.CallRecording.objects.get().status, self.storage.objects), ("deleted", {}))


class VoiceStatusTests(VoiceOperationsBase):
    def report(self, **components):
        body = {"instanceId": "w1", "activeCalls": 0, "outboxPending": 0, "components": {
            name: {"state": components.get(name, "ok"), "reason": ""} for name in ("livekit", "sip", "stt", "tts")}}
        return self.post_signed("/api/v1/voice/status/", body)

    def status(self, role="owner"):
        with patch("core.storage.check", return_value="ok"):
            return self.api(role, "getVoiceStatus")

    def test_reasons_are_shown_without_internal_details(self):
        states = {x["key"]: x for x in self.status().json()["components"]}
        self.assertEqual((states["worker"]["reason"], states["livekit"]["state"]), ("worker_offline", "unavailable"))
        self.assertEqual(self.report().status_code, 200)
        line = self.status("admin").json()["line"]
        self.assertEqual((line["ready"], line["testMode"], line["reasons"]), (True, True, []))
        self.report(tts="not_configured")
        line = self.status().json()["line"]
        self.assertEqual((line["ready"], line["reasons"][0]["code"]), (False, "service_tts"))
        self.assertEqual(self.status("staff").status_code, 403)

    def test_a_silent_worker_is_offline(self):
        self.report()
        m.VoiceGatewayStatus.objects.update(reported_at=timezone.now() - timedelta(minutes=2))
        self.assertFalse(self.status().json()["line"]["ready"])

    def test_readiness_does_not_depend_on_optional_providers(self):
        response = self.client.get("/ready/?optional=1")
        self.assertEqual((response.status_code, response.json()["optional"]["worker"]), (200, "unavailable"))


@override_settings(LIVEKIT_PUBLIC_URL="wss://lk.example", LIVEKIT_API_KEY="key", LIVEKIT_API_SECRET="secret", **OFFLINE)
class BrowserTestCallTests(VoiceOperationsBase):
    report = VoiceStatusTests.report

    def start_test(self, role="owner"):
        user, _ = get_user_model().objects.get_or_create(username=f"{role}-web@example.com")
        m.Membership.objects.get_or_create(company=self.a, user=user, defaults={"role": role})
        with patch("core.storage.check", return_value="ok"):
            return self.client.post("/api/v1/commands/startVoiceTest/", {"args": []}, format="json",
                                    HTTP_AUTHORIZATION=f"Bearer {issue_session(user, True)}", HTTP_X_COMPANY_ID=str(self.a.pk))

    def test_token_carries_the_call_and_nothing_is_billed(self):
        import base64

        self.assertEqual(self.start_test().json()["reason"], "worker_offline")
        self.report()
        self.assertEqual(self.start_test("staff").status_code, 403)
        first, second = self.start_test().json(), self.start_test().json()
        self.assertEqual(m.Call.objects.get(pk=first["callId"]).end_reason, "replaced")
        claims = json.loads(base64.urlsafe_b64decode(second["token"].split(".")[1] + "=="))
        self.assertEqual((claims["video"]["canUpdateOwnMetadata"], claims["exp"] - claims["nbf"] < 200), (False, True))
        route = json.loads(claims["attributes"]["allmanager.route"])
        routed = {"callId": route["callId"], "sessionToken": route["sessionToken"]}
        self.assertIn("1 500", self.turn(routed, "Сколько стоит замена масла?", "web-turn-1")["text"])
        start = timezone.now()
        self.event(route["externalCallId"], "call.active", 1, occurred=start)
        self.event(route["externalCallId"], "call.ended", 2, occurred=start + timedelta(seconds=40))
        call = m.Call.objects.get(pk=second["callId"])
        self.assertEqual((call.duration_s, call.billed_seconds, call.flags), (40, 0, ["web_test"]))


class NumberCommandTests(VoiceOperationsBase):
    def run_command(self, company, e164="+996555100700", **options):
        from io import StringIO

        from django.core.management import call_command

        out = StringIO()
        call_command("voice_number", company_id=str(company.pk), e164=e164, trunk=TRUNK, stdout=out, **options)
        return out.getvalue()

    def test_number_is_bound_once_and_cannot_be_taken_from_another_company(self):
        from django.core.management import CommandError

        self.assertIn("добавлен", self.run_command(self.b, lines=2, staff_phone="+996700999888"))
        self.assertIn("обновлён", self.run_command(self.b, lines=3))
        self.assertEqual(self.route(external="nc-1", dialed="+996555100700").json()["companyId"], str(self.b.pk))
        self.assertEqual(m.Staff.objects.get(company=self.b).transfer_phone, "+996700999888")
        for company, number in ((self.a, "+996555100700"), (self.b, "0555")):
            with self.assertRaises(CommandError):
                self.run_command(company, number)

    def test_missing_conditions_are_listed(self):
        m.Subscription.objects.filter(company=self.b).update(paid=False)
        self.assertIn("оплатить", self.run_command(self.b))


class AnthropicStreamTests(SimpleTestCase):
    def serve(self, events):
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
                for event in events:
                    self.wfile.write(f"event: {event['type']}\ndata: {json.dumps(event)}\n\n".encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.handle_request, daemon=True).start()
        self.addCleanup(server.server_close)
        provider = AnthropicProvider("key", "model", 5)
        provider.endpoint = f"http://127.0.0.1:{server.server_port}"
        return provider.stream("s", [{"role": "user", "text": "?"}], [], 100)

    def test_text_and_tool_calls_are_assembled(self):
        stream = self.serve([
            {"type": "message_start", "message": {"usage": {"input_tokens": 7}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
            {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Секунду."}},
            {"type": "content_block_start", "index": 1, "content_block": {"type": "tool_use", "id": "t", "name": "get_service", "input": {}}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '{"query": '}},
            {"type": "content_block_delta", "index": 1, "delta": {"type": "input_json_delta", "partial_json": '"масло"}'}},
            {"type": "message_delta", "delta": {}, "usage": {"output_tokens": 9}}, {"type": "message_stop"}])
        self.assertEqual(next(stream), "Секунду.")
        with self.assertRaises(StopIteration) as done:
            next(stream)
        result = done.exception.value
        self.assertEqual((result.text, result.tool_calls, result.input_tokens, result.output_tokens),
                         ("Секунду.", [ToolCall("t", "get_service", {"query": "масло"})], 7, 9))

    def test_a_cut_stream_is_an_error_not_a_short_answer(self):
        with self.assertRaises(LlmUnavailable):
            list(self.serve([{"type": "message_start", "message": {}}]))
