"""Speech adapters against local fake servers with the documented wire format, and the audio helpers.
No request leaves this machine; behaviour of the paid services is checked separately (doctor --speak)."""

import asyncio
import base64
import json
import tempfile
import unittest
from pathlib import Path

import aiohttp
import numpy as np
from aiohttp import web

from voice_gateway import audio, config, speech

ENV = {"VOICE_SERVICE_KEY_SECRET": "s", "LIVEKIT_URL": "ws://x", "LIVEKIT_API_KEY": "k", "LIVEKIT_API_SECRET": "s", "VOICE_TRUNK_ID": "t"}


def settings(**env):
    return config.load({**ENV, **env})


class ConfigTests(unittest.TestCase):
    def test_missing_and_wrong_values_are_named(self):
        with self.assertRaisesRegex(config.ConfigError, "LIVEKIT_URL"):
            config.load({k: v for k, v in ENV.items() if k != "LIVEKIT_URL"})
        with self.assertRaisesRegex(config.ConfigError, "VOICE_STT_PROVIDER"):
            settings(VOICE_STT_PROVIDER="magic")

    def test_secret_comes_from_the_shared_json_and_never_from_repr(self):
        value = config.load({**{k: v for k, v in ENV.items() if k != "VOICE_SERVICE_KEY_SECRET"},
                             "VOICE_SERVICE_KEYS_JSON": '{"gateway-1": "top-secret"}', "ELEVENLABS_API_KEY": "el-secret"})
        self.assertEqual(value.key_secret, "top-secret")
        self.assertNotIn("secret", repr(value).replace("key_secret", ""))

    def test_test_mode_is_explicit(self):
        self.assertFalse(settings().test_mode)
        self.assertEqual(config.provider_problem(settings(), "stt"), "not_configured")
        self.assertTrue(settings(VOICE_TTS_PROVIDER="test").test_mode)
        self.assertEqual(config.provider_problem(settings(VOICE_TTS_PROVIDER="elevenlabs", ELEVENLABS_API_KEY="k"), "tts"), "not_configured")


class AudioTests(unittest.TestCase):
    def test_unfinished_phrases_wait_longer(self):
        for text in ("Мне бы на", "Запишите меня в", "мой номер 0555 12", "Я хотел спросить,", "э-э"):
            self.assertEqual(audio.endpoint_delay_ms(text, 500, 700, 1300), 1300, text)
        for text in ("", "Запишите меня на субботу", "0555 123 456", "Да"):
            self.assertEqual(audio.endpoint_delay_ms(text, 500, 700, 1300), 700, text)
        self.assertEqual(audio.endpoint_delay_ms("Сколько стоит замена масла?", 500, 700, 1300), 500)

    def test_stereo_recording_keeps_positions_and_drops_unheard_speech(self):
        with tempfile.TemporaryDirectory() as directory:
            recorder = audio.StereoRecorder(directory, "call", {"companyId": "c", "externalCallId": "e"})
            recorder.write(0, audio.RATE, audio.tone(600, 1000))
            recorder.write(1, audio.RATE * 2, audio.tone(900, 2000))
            recorder.cut(1, audio.RATE * 3)
            recorder.close()
            continued = audio.StereoRecorder(directory, "call", {"companyId": "c", "externalCallId": "e"})  # after a restart
            continued.write(1, audio.RATE * 4, audio.tone(1200, 500))
            continued.close()
            path, duration = audio.encode_mp3(Path(directory) / "call")
            self.assertEqual(duration, 4500)
            self.assertGreater(path.stat().st_size, 10_000)
            right = np.fromfile(Path(directory) / "call.right.raw", np.int16)
            self.assertEqual(np.abs(right[audio.RATE * 3 + 10:audio.RATE * 4 - 10]).max(), 0)
            self.assertAlmostEqual(audio.dominant_frequency(right[audio.RATE * 4:].tobytes()), 1200, delta=5)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

    def test_webrtc_detector_ignores_silence_and_line_noise(self):
        vad = audio.make_vad("webrtc")
        noise = np.random.default_rng(1).normal(0, 60, audio.FRAME_SAMPLES * 200).astype(np.int16).tobytes()
        frames = [noise[i:i + audio.FRAME_BYTES] for i in range(0, len(noise), audio.FRAME_BYTES)]
        self.assertLess(sum(vad(f) for f in frames), 5)


class FakeElevenLabs:
    """The parts of the ElevenLabs API that the adapters use."""

    def __init__(self):
        self.audio, self.requests, self.sessions = bytearray(), [], 0
        self.fail_commit = None
        self.drop_after = None
        self.tts_status = 200
        self.tts_cut = False

    async def stt(self, request):
        self.requests.append(dict(request.query))
        if request.headers.get("xi-api-key") != "good":
            return web.Response(status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sessions += 1
        self.audio = bytearray()
        await ws.send_json({"message_type": "session_started", "session_id": "s", "config": {}})
        chunks = 0
        async for message in ws:
            data = json.loads(message.data)
            assert set(data) == {"message_type", "audio_base_64", "commit", "sample_rate"}
            self.audio += base64.b64decode(data["audio_base_64"])
            chunks += 1
            if self.drop_after and chunks >= self.drop_after:
                self.drop_after = None
                await ws.close()
                break
            if data["commit"]:
                if self.fail_commit:
                    await ws.send_json({"message_type": self.fail_commit, "error": "x"})
                else:
                    await ws.send_json({"message_type": "committed_transcript", "text": f" {len(self.audio)} байт "})
            else:
                await ws.send_json({"message_type": "partial_transcript", "text": "мне бы на"})
        return ws

    async def tts(self, request):
        body = await request.json()
        self.requests.append({**body, **request.query, "voice": request.match_info["voice"]})
        if self.tts_status != 200:
            return web.Response(status=self.tts_status)
        response = web.StreamResponse()
        await response.prepare(request)
        for part in (b"\x01\x02\x03", b"\x04\x05\x06\x07\x08"):  # a sample split between chunks
            await response.write(part)
            await asyncio.sleep(0.01)
            if self.tts_cut:
                request.transport.abort()
                break
        return response

    async def models(self, request):
        if request.headers.get("xi-api-key") != "good":
            return web.Response(status=401)
        return web.json_response([{"model_id": "eleven_v4_turbo"}])


class ElevenLabsTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.fake = FakeElevenLabs()
        app = web.Application()
        app.add_routes([web.get("/v1/speech-to-text/realtime", self.fake.stt),
                        web.post("/v1/text-to-speech/{voice}/stream", self.fake.tts), web.get("/v1/models", self.fake.models)])
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        self.http = aiohttp.ClientSession()
        self.errors = []

    async def asyncTearDown(self):
        await self.http.close()
        await self.runner.cleanup()

    def config(self, **env):
        return settings(**{"ELEVENLABS_URL": self.url, "ELEVENLABS_API_KEY": "good", "ELEVENLABS_VOICE_ID": "v", "VOICE_STT_PROVIDER": "elevenlabs",
                           "VOICE_TTS_PROVIDER": "elevenlabs", "VOICE_STT_TIMEOUT_S": "1", "VOICE_TTS_TIMEOUT_S": "1", **env})

    def error(self, side, code):
        self.errors.append((side, code))

    async def test_phrases_share_one_session_and_give_partials(self):
        stt = speech.SttChain(self.http, self.config(), ["ru"], self.error)
        await stt.push(b"\0" * 640)
        await asyncio.sleep(0.05)
        self.assertEqual(stt.partial, "мне бы на")
        self.assertEqual(await stt.finish(), "640 байт")
        await stt.push(b"\0" * 320)
        self.assertEqual(await stt.finish(), "960 байт")
        await stt.close()
        self.assertEqual((self.fake.sessions, self.fake.requests[0]),
                         (1, {"model_id": "scribe_v2_realtime", "audio_format": "pcm_16000", "commit_strategy": "manual", "language_code": "ru"}))

    async def test_a_dropped_connection_replays_the_phrase(self):
        self.fake.drop_after = 2
        stt = speech.SttChain(self.http, self.config(), ["ru", "ky"], self.error)
        for _ in range(4):
            await stt.push(b"\0" * 640)
            await asyncio.sleep(0.02)
        self.assertEqual(await stt.finish(), "2560 байт")
        await stt.close()
        self.assertEqual(self.fake.sessions, 2)
        self.assertNotIn("language_code", self.fake.requests[0])  # two languages: detection

    async def test_empty_audio_is_silence_and_errors_go_to_the_backup(self):
        self.fake.fail_commit = "insufficient_audio_activity"
        stt = speech.SttChain(self.http, self.config(), [], self.error)
        await stt.push(b"\0" * 640)
        self.assertEqual(await stt.finish(), "")
        await stt.close()
        self.fake.fail_commit = "quota_exceeded"
        stt = speech.SttChain(self.http, self.config(VOICE_STT_FALLBACK="test"), [], self.error)
        await stt.push(audio.tone(speech.phrase_frequency(1), 600))
        self.assertEqual(await stt.finish(), speech.PHRASES[1])
        self.assertIn(("stt", "quota_exceeded"), self.errors)
        self.assertEqual(stt.provider, "test:tones")

    async def test_wrong_key_without_a_backup_is_a_named_failure(self):
        stt = speech.SttChain(self.http, self.config(ELEVENLABS_API_KEY="bad"), [], self.error)
        with self.assertRaises(speech.SpeechUnavailable):
            await stt.push(b"\0" * 640)
        self.assertEqual(self.errors, [("stt", "rejected")])
        self.assertEqual(await speech.elevenlabs_check(self.http, self.config(ELEVENLABS_API_KEY="bad"), "stt"), "rejected")
        self.assertEqual(await speech.elevenlabs_check(self.http, self.config(), "tts"), "ok")
        self.assertEqual(await speech.elevenlabs_check(self.http, self.config(ELEVENLABS_TTS_MODEL="old"), "tts"), "rejected")

    async def test_tts_keeps_samples_whole_and_selects_the_kyrgyz_voice(self):
        tts = speech.TtsChain(self.http, self.config(ELEVENLABS_VOICE_ID_KY="kyrgyz"), self.error)
        chunks = [c async for c in tts.synthesize("Саламатсызбы, көмөк керекпи?", speech.text_language("көмөк", ["ru", "ky"]))]
        self.assertEqual(b"".join(chunks), bytes(range(1, 9)))
        self.assertTrue(all(len(c) % 2 == 0 for c in chunks))
        sent = self.fake.requests[-1]
        self.assertEqual((sent["voice"], sent["language_code"], sent["output_format"], sent["model_id"]),
                         ("kyrgyz", "ky", "pcm_16000", "eleven_v4_turbo"))
        self.assertEqual(speech.text_language("Здравствуйте", ["ru", "ky"]), "ru")

    async def test_tts_switches_only_before_the_first_sound(self):
        self.fake.tts_status = 500
        tts = speech.TtsChain(self.http, self.config(VOICE_TTS_FALLBACK="test"), self.error)
        self.assertGreater(len(b"".join([c async for c in tts.synthesize("Алло", "ru")])), 1000)
        self.assertEqual(self.errors, [("tts", "http_500")])
        self.fake.tts_status, self.fake.tts_cut, self.errors = 200, True, []
        tts = speech.TtsChain(self.http, self.config(VOICE_TTS_FALLBACK="test"), self.error)
        self.assertLess(len(b"".join([c async for c in tts.synthesize("Алло", "ru")])), 10)
        self.assertEqual(tts.index, 0)


if __name__ == "__main__":
    unittest.main()
