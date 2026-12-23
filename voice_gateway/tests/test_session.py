"""CallSession with a scripted room and scripted Django: timing rules that are hard to hit with a phone."""

import asyncio
import json
import tempfile
import time
import unittest
from types import SimpleNamespace

import aiohttp
from aiohttp import web

from voice_gateway import audio, session, speech
from voice_gateway.client import GatewayError
from voice_gateway.media import call_info, e164, mask, sip_health
from voice_gateway.outbox import Outbox
from voice_gateway.tests.test_speech import settings

SILENCE = b"\0" * audio.FRAME_BYTES


class FakeRoom:
    """Plays in real time like a phone line and feeds 20 ms frames from the caller."""

    def __init__(self):
        self.frames, self.dtmf = asyncio.Queue(), asyncio.Queue()
        self.caller_gone, self.staff_gone = asyncio.Event(), asyncio.Event()
        self.disconnect_reason, self.until, self.clears = "", 0.0, 0

    async def join(self):
        return SimpleNamespace(kind=3, attributes={"sip.callID": "SCL_1", "sip.trunkPhoneNumber": "996555100100", "sip.phoneNumber": "+996700000001"})

    async def answer(self):
        self.task = asyncio.create_task(self._line())
        return True

    async def _line(self):
        self.tone, following = None, time.monotonic()
        while True:
            following += audio.FRAME_MS / 1000
            await asyncio.sleep(max(0, following - time.monotonic()))
            frame = SILENCE
            if self.tone:
                frame, self.tone = self.tone[:audio.FRAME_BYTES], self.tone[audio.FRAME_BYTES:]
                frame = frame.ljust(audio.FRAME_BYTES, b"\0")
            self.frames.put_nowait((0, frame))

    def say(self, index, ms=500):
        self.tone = audio.tone(speech.phrase_frequency(index), ms)

    async def play(self, pcm):
        self.until = max(self.until, time.monotonic()) + len(pcm) / 2 / audio.RATE
        await asyncio.sleep(max(0, self.until - time.monotonic() - 0.4))

    def queued_ms(self):
        return max(0, int((self.until - time.monotonic()) * 1000))

    def stop_playing(self):
        self.clears += 1
        self.until = time.monotonic()

    async def leave(self):
        self.task.cancel()


class FakeServer:
    def __init__(self, room, outcome=("no_answer", 0.05)):
        self.room, self.outcome, self.closed, self.cancelled = room, outcome, 0, False

    async def close_room(self, name):
        self.closed += 1

    async def dial(self, room, target, timeout):
        try:
            await asyncio.sleep(self.outcome[1])
        except asyncio.CancelledError:
            self.cancelled = True
            raise
        return {"result": self.outcome[0], "waitMs": int(self.outcome[1] * 1000), "identity": "staff-1", "reason": ""}


class FakeDjango:
    def __init__(self, **route):
        self.answer = {"allowed": True, "companyId": "c", "callId": "id", "sessionToken": "t", "greeting": "Здравствуйте.",
                       "languages": ["ru"], "maxCallSeconds": 600, "lastSequence": 0, "state": "received", **route}
        self.sent, self.turns, self.fallbacks, self.replies = [], [], [], {}
        self.turn_errors = []

    def route(self, *args):
        return self.answer

    canonical = staticmethod(lambda body: json.dumps(body).encode())

    def send_raw(self, path, raw, call_session=None):
        body = json.loads(raw)
        self.sent.append((path.rstrip("/").rsplit("/", 1)[1], body))
        return 200, {"message": "Заявка №7 создана.", "leadNumber": 7} if "transfer-result" in path else {}

    def call_action(self, call_id, token, action, payload=None):
        self.fallbacks.append((action, payload))
        if action == "transfer-result":
            return {"message": "Заявка №7 создана.", "leadNumber": 7}
        return {"message": "Заявка №8 создана.", "leadNumber": 8, "transfer": None}

    def turn_stream(self, call_id, token, message, turn_id, timeout_s):
        self.turns.append((message, turn_id))
        if self.turn_errors:
            raise self.turn_errors.pop(0)
        reply = self.replies.get(message, {"text": "Первое предложение ответа. Второе предложение ответа."})
        first = reply["text"].split(". ")[0]
        if len(first) < len(reply["text"]):
            yield {"type": "say", "text": first + "."}
        yield {"type": "final", "reply": reply, "remainder": ""}

    def kinds(self):
        return [body["kind"] for name, body in self.sent if name == "events"]

    def last_event(self):
        return [body for name, body in self.sent if name == "events"][-1]

    def reports(self, kind):
        return [item for name, body in self.sent if name == "report" for item in body["items"] if item["type"] == kind]


class SessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.room, self.django = FakeRoom(), FakeDjango()
        self.server = FakeServer(self.room)

    async def asyncTearDown(self):
        self.directory.cleanup()

    def start(self, stt=None, tts=None, **env):
        config = settings(**{"VOICE_STT_PROVIDER": "test", "VOICE_TTS_PROVIDER": "test", "VOICE_VAD": "energy",
                             "VOICE_DATA_DIR": self.directory.name, "VOICE_SILENCE_PROMPT_S": env.pop("silence", "30"),
                             "VOICE_ENDPOINT_UNSURE_MS": "300", **env})
        self.session = session.CallSession(config, self.django, Outbox(), self.server, None, "call_1", media=self.room, stt=stt, tts=tts)
        return asyncio.create_task(self.session.run())

    async def until(self, condition, timeout=6):
        deadline = time.monotonic() + timeout
        while not condition():
            self.assertLess(time.monotonic(), deadline, "условие не наступило")
            await asyncio.sleep(0.01)

    async def hang_up(self, task):
        self.room.disconnect_reason = "client"
        self.room.caller_gone.set()
        return await asyncio.wait_for(task, 8)

    async def idle(self):
        await self.until(lambda: hasattr(self.room, "tone") and not self.session.ai_speaking and self.session.last_activity > 0
                         and self.django.kinds()[-1:] == ["call.active"])
        await asyncio.sleep(0.6)
        await self.until(lambda: not self.session.ai_speaking)

    async def test_turn_is_measured_from_the_last_sound_of_the_caller(self):
        task = self.start()
        await self.idle()
        self.room.say(1)
        await self.until(lambda: self.django.reports("turn"))
        turn = self.django.reports("turn")[0]
        self.assertEqual(self.django.turns[0][0], speech.PHRASES[1])
        self.assertGreaterEqual(turn["timing"]["responseMs"], 300)  # the pause that ends a phrase is part of the delay
        self.assertLess(turn["timing"]["responseMs"], 900)
        self.assertFalse(turn["ai"]["interrupted"])
        self.assertEqual(turn["ai"]["spokenText"], "Первое предложение ответа. Второе предложение ответа.")
        self.assertEqual((await self.hang_up(task))["reason"], "client")
        self.assertEqual(self.django.kinds(), ["call.connecting", "call.active", "call.ended"])
        self.assertEqual(self.server.closed, 1)

    async def test_barge_in_stops_the_voice_quickly_and_keeps_only_heard_words(self):
        task = self.start()
        await self.idle()
        self.room.say(1)
        await self.until(lambda: self.session.ai_speaking)
        await asyncio.sleep(0.5)
        self.room.say(2)
        await self.until(lambda: len(self.django.turns) == 2)
        await self.until(lambda: self.django.reports("turn"))
        turn = self.django.reports("turn")[0]
        self.assertTrue(turn["ai"]["interrupted"])
        self.assertLess(turn["timing"]["bargeInStopMs"], 200)
        self.assertNotIn("Второе", turn["ai"]["spokenText"])
        await self.hang_up(task)

    async def test_a_cough_does_not_swallow_the_answer(self):
        task = self.start()
        await self.idle()
        self.room.say(1)
        await self.until(lambda: self.session.ai_speaking)
        await asyncio.sleep(0.4)
        self.room.tone = audio.tone(5000, 200)  # loud, but not a phrase
        await self.until(lambda: any("Второе" in x["text"] for x in self.django.reports("line")))
        self.assertEqual(len(self.django.turns), 1)
        await self.hang_up(task)

    async def test_retry_of_a_turn_uses_the_same_id(self):
        self.django.turn_errors = [ConnectionError(), ConnectionError()]
        task = self.start()
        await self.idle()
        self.room.say(1)
        await self.until(lambda: self.django.reports("turn"), 8)
        self.assertEqual((len(self.django.turns), len({t for _, t in self.django.turns})), (3, 1))
        await self.hang_up(task)

    async def test_unreachable_backend_ends_without_promises(self):
        self.django.turn_errors = [ConnectionError()] * 4
        task = self.start()
        await self.idle()
        self.room.say(1)
        result = await asyncio.wait_for(task, 12)
        self.assertEqual((result["status"], result["reason"]), ("failed", "backend_unavailable"))
        self.assertFalse([x for x in self.django.reports("line") if "№" in x["text"]])

    async def test_missed_transfer_returns_to_the_ai_with_the_saved_text(self):
        self.django.replies[speech.PHRASES[4]] = {"text": "Соединяю.", "transfer": {"transferId": "x", "targetE164": "+996700111222", "timeoutS": 5}}
        task = self.start()
        await self.idle()
        self.room.say(4)
        await self.until(lambda: any("№7" in x["text"] for x in self.django.reports("line")))
        self.assertEqual(self.session.mode, "ai")
        await self.hang_up(task)
        self.assertEqual(self.django.kinds(), ["call.connecting", "call.active", "call.transferring", "call.active", "call.ended"])
        self.assertEqual(self.django.last_event()["payload"]["outcome"], "lead_created")

    async def test_caller_who_leaves_during_ringing_cancels_the_second_leg(self):
        self.server.outcome = ("answered", 30)
        self.django.replies[speech.PHRASES[4]] = {"text": "Соединяю.", "transfer": {"transferId": "x", "targetE164": "+996700111222", "timeoutS": 20}}
        task = self.start()
        await self.idle()
        self.room.say(4)
        await self.until(lambda: self.session.mode == "dialing")
        result = await self.hang_up(task)
        self.assertEqual((result["reason"], self.server.cancelled), ("client_left_transfer", True))

    async def test_answered_transfer_silences_the_ai_until_someone_leaves(self):
        self.server.outcome = ("answered", 0.05)
        self.django.replies[speech.PHRASES[4]] = {"text": "Соединяю.", "transfer": {"transferId": "x", "targetE164": "+996700111222", "timeoutS": 20}}
        task = self.start(silence="1")
        await self.idle()
        self.room.say(4)
        await self.until(lambda: self.session.mode == "staff")
        self.room.say(1)
        await asyncio.sleep(1.5)
        self.assertEqual((len(self.django.turns), self.session.ai_speaking), (1, False))
        self.room.staff_gone.set()
        result = await asyncio.wait_for(task, 5)
        self.assertEqual((result["reason"], result["outcome"]), ("staff", "transferred"))

    async def test_silence_gets_two_questions_and_a_goodbye(self):
        result = await asyncio.wait_for(self.start(silence="0.3"), 25)
        self.assertEqual(result["reason"], "silence")
        self.assertEqual(len(self.django.reports("line")), 4)

    async def test_long_call_is_closed_with_a_saved_callback(self):
        self.django.answer["maxCallSeconds"] = 1
        self.addCleanup(setattr, session, "max", max)
        session.max = lambda *values: 1.0 if values[0] == 30.0 else max(*values)  # the floor is 30 s in production
        result = await asyncio.wait_for(self.start(), 10)
        self.assertEqual((result["status"], result["reason"]), ("ended", "duration"))
        self.assertEqual(self.django.fallbacks[-1], ("fallback", {"reason": "duration", "transfer": False}))

    async def test_speech_failure_uses_the_server_fallback(self):
        class Dead:
            partial, provider, seconds, characters = "", "", 0, 0

            async def open(self):
                pass

            async def push(self, pcm):
                raise speech.SpeechUnavailable("closed")

            async def close(self):
                pass

            async def synthesize(self, text, language):
                raise speech.SpeechUnavailable("no_provider")
                yield b""

        task = self.start(stt=Dead())
        await self.idle()
        self.room.say(1)
        self.assertEqual((await asyncio.wait_for(task, 10))["reason"], "stt_unavailable")
        self.room = FakeRoom()
        self.server = FakeServer(self.room)
        self.assertEqual((await asyncio.wait_for(self.start(tts=Dead()), 10))["reason"], "tts_unavailable")

    async def test_shutdown_leaves_a_terminal_event(self):
        task = self.start()
        await self.idle()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual((self.django.last_event()["kind"], self.django.last_event()["payload"]["reason"]), ("call.failed", "gateway_shutdown"))

    async def test_reply_taken_by_the_background_sender_is_asked_for_again(self):
        self.django.replies[speech.PHRASES[4]] = {"text": "Соединяю.", "transfer": {"transferId": "x", "targetE164": "+996700111222", "timeoutS": 5}}
        original = self.django.send_raw
        self.django.send_raw = lambda path, raw, call_session=None: (200, {}) if "transfer-result" in path else original(path, raw, call_session)
        task = self.start()
        await self.idle()
        self.room.say(4)
        await self.until(lambda: any("№7" in x["text"] for x in self.django.reports("line")))
        await self.hang_up(task)

    async def test_operator_takeover_hands_the_caller_over_instead_of_hanging_up(self):
        self.django.turn_errors = [GatewayError(409, {"detail": "Диалог перехвачен оператором."})]
        task = self.start()
        await self.idle()
        self.room.say(1)
        result = await asyncio.wait_for(task, 10)
        self.assertEqual(result["reason"], "operator")
        self.assertEqual(self.django.fallbacks[-1], ("fallback", {"reason": "operator", "transfer": True}))

    async def test_missing_speech_provider_refuses_before_the_answer(self):
        answered = []
        self.room.answer = lambda: answered.append(1)
        self.room.leave = lambda: asyncio.sleep(0)
        result = await asyncio.wait_for(self.start(VOICE_TTS_PROVIDER="none"), 5)
        self.assertEqual((result["reason"], answered, self.server.closed), ("speech_not_configured", [], 1))
        self.assertEqual(self.django.last_event()["payload"], {"reason": "speech_not_configured", "outcome": "missed"})

    async def test_words_cut_by_a_transfer_do_not_leak_into_the_next_phrase(self):
        task = self.start()
        await self.idle()
        self.room.say(1, ms=2000)
        await self.until(lambda: self.session.in_speech)
        self.session.mode = "dialing"
        await asyncio.sleep(2.2)
        self.session._drop_heard()
        self.session.mode = "ai"
        self.room.say(5)
        await self.until(lambda: self.django.turns)
        self.assertEqual(self.django.turns[0][0], speech.PHRASES[5])
        await self.hang_up(task)

    async def test_service_phrases_follow_the_language_of_the_caller(self):
        self.django.answer["languages"] = ["ky"]
        await asyncio.wait_for(self.start(silence="0.3"), 25)
        self.assertIn("Линиядасызбы", " ".join(x["text"] for x in self.django.reports("line")))

    async def test_refused_call_is_never_answered(self):
        self.django.answer = {"allowed": False, "reason": "ai_off"}
        self.assertEqual(await self.start(), {"status": "refused", "reason": "ai_off"})
        self.assertEqual((self.server.closed, self.django.sent), (1, []))


class RealtimeTests(unittest.IsolatedAsyncioTestCase):
    """The OpenAI Realtime engine against a local server with the documented events."""

    async def test_conversation_with_a_function_and_a_transfer(self):
        received = []
        tone = audio.tone(440, 200)

        async def realtime(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            import base64
            async for message in ws:
                event = json.loads(message.data)
                received.append(event)
                if event["type"] == "response.create" and len([e for e in received if e["type"] == "response.create"]) == 1:
                    await ws.send_json({"type": "response.output_audio.delta", "item_id": "i1", "delta": base64.b64encode(tone).decode()})
                    await ws.send_json({"type": "response.output_audio_transcript.done", "transcript": "Здравствуйте."})
                    await ws.send_json({"type": "response.done", "response": {"status": "completed", "usage": {"input_tokens": 5, "output_tokens": 7}, "output": []}})
                    await ws.send_json({"type": "conversation.item.input_audio_transcription.completed", "transcript": "Соедините с человеком"})
                    await ws.send_json({"type": "response.done", "response": {"status": "completed", "output": [
                        {"type": "function_call", "call_id": "call_1", "name": "transfer_to_human", "arguments": "{}"}]}})
            return ws

        app = web.Application()
        app.add_routes([web.get("/v1/realtime", realtime)])
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        class Django(FakeDjango):
            def call_action(self, call_id, token, action, payload=None):
                self.fallbacks.append((action, payload))
                if action == "context":
                    return {"instructions": "Правила", "tools": [{"name": "transfer_to_human", "description": "d", "input_schema": {"type": "object"}}]}
                return {"result": {"ok": True}, "transfer": {"transferId": "x", "targetE164": "+996700111222", "timeoutS": 5}}

        with tempfile.TemporaryDirectory() as directory:
            async with aiohttp.ClientSession() as http:
                room, django = FakeRoom(), Django()
                server = FakeServer(room)
                config = settings(VOICE_ENGINE="openai_realtime", OPENAI_API_KEY="k", OPENAI_REALTIME_MODEL="m", VOICE_DATA_DIR=directory,
                                  OPENAI_REALTIME_URL=f"ws://127.0.0.1:{port}/v1/realtime")
                call = session.CallSession(config, django, Outbox(), server, http, "call_1", media=room)
                result = await asyncio.wait_for(call.run(), 10)
        await runner.cleanup()
        self.assertEqual((result["status"], result["reason"]), ("ended", "transfer_no_answer"))
        self.assertEqual(received[0]["session"]["instructions"], "Правила")
        self.assertEqual([p["name"] for a, p in django.fallbacks if a == "tools"], ["transfer_to_human"])
        self.assertIn(("caller", "Соедините с человеком"), [(x["speaker"], x["text"]) for x in django.reports("line")])
        self.assertEqual(django.reports("usage")[0]["usage"]["realtimeOutputTokens"], 7)


class SipHealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_overload_and_silence_are_different_problems(self):
        status = [200]
        app = web.Application()
        app.add_routes([web.get("/", lambda request: web.Response(status=status[0]))])
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        config = settings(VOICE_SIP_HEALTH_URL=f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/")
        async with aiohttp.ClientSession() as http:
            self.assertEqual(await sip_health(http, config), "")
            status[0] = 503
            self.assertEqual(await sip_health(http, config), "overloaded")
            await runner.cleanup()
            self.assertEqual(await sip_health(http, config), "unavailable")


class MetadataTests(unittest.TestCase):
    def test_numbers_from_sip_are_normalised_or_hidden(self):
        same = ("996555100100", "sip:+996555100100@10.0.0.1", "+996 (555) 100-100", "0555100100", "555100100", "+0555100100", "+555100100", "00996555100100")
        self.assertEqual({e164(x) for x in same}, {"+996555100100"})
        self.assertEqual([e164(x) for x in ("anonymous", "", "101")], [""] * 3)
        self.assertEqual([e164("87011234567", "7"), e164("+77011234567", "7"), e164("+77011234567")], ["+77011234567"] * 3)
        self.assertEqual(mask("+996555100100"), "***100")
        person = SimpleNamespace(kind=3, attributes={"sip.callID": "1", "allmanager.trunk": "beeline", "sip.trunkPhoneNumber": "996555100100"})
        self.assertEqual(call_info(person, "default"), {"external_id": "1", "dialed": "+996555100100", "caller": "", "trunk_id": "beeline"})


if __name__ == "__main__":
    unittest.main()
