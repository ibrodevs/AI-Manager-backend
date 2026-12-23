"""Streaming speech interfaces and their providers.

STT: one session per call. Audio of a phrase is pushed while the caller talks; `finish` returns its text.
TTS: `synthesize` yields PCM as soon as the provider sends it; closing the iterator cancels the request.
A provider never invents a result: any failure is SpeechUnavailable with a stable code."""

import asyncio
import base64
import contextlib
import json
import re
from pathlib import Path

import aiohttp

from . import audio

KYRGYZ_LETTERS = re.compile(r"[ңөүҢӨҮ]")


class SpeechUnavailable(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def text_language(text, languages):
    """Kyrgyz is recognised by its own letters; otherwise the company's first language is used."""
    if "ky" in languages and KYRGYZ_LETTERS.search(text or ""):
        return "ky"
    return next((code for code in languages if code != "ky"), None) or (languages[0] if languages else "ru")


def _http_code(status):
    if status in (401, 403):
        return "rejected"
    return "quota" if status in (402, 429) else f"http_{status}"


# ---- ElevenLabs ---------------------------------------------------------------------------

class ElevenLabsStt:
    """Scribe realtime over one websocket with manual commits: this worker decides where a phrase ends."""

    name = "elevenlabs"
    # Replies that mean "there was nothing to transcribe", not "the service is broken".
    EMPTY = {"insufficient_audio_activity", "commit_throttled"}
    ERRORS = {"error", "auth_error", "quota_exceeded", "unaccepted_terms", "rate_limited", "queue_overflow",
              "resource_exhausted", "session_time_limit_exceeded", "input_error", "invalid_request",
              "chunk_size_exceeded", "transcriber_error"}

    def __init__(self, http, config, languages=()):
        self.http, self.config = http, config
        self.languages = list(languages)
        self.model = config.elevenlabs_stt_model
        self.partial = ""
        self.ws = self.reader = None
        self.final = None
        self.error = None

    async def connect(self):
        params = {"model_id": self.model, "audio_format": f"pcm_{audio.RATE}", "commit_strategy": "manual"}
        if len(self.languages) == 1:
            params["language_code"] = self.languages[0]  # several languages: automatic detection
        try:
            self.ws = await self.http.ws_connect(
                self.config.elevenlabs_url.replace("http", "ws", 1) + "/v1/speech-to-text/realtime",
                params=params, headers={"xi-api-key": self.config.elevenlabs_key},
                timeout=aiohttp.ClientWSTimeout(ws_close=2), heartbeat=15,
            )
            first = await asyncio.wait_for(self.ws.receive(), self.config.stt_timeout_s)
            hello = json.loads(first.data) if first.type == aiohttp.WSMsgType.TEXT else {}
        except aiohttp.WSServerHandshakeError as exc:
            raise SpeechUnavailable(_http_code(exc.status)) from exc
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
            await self.close()
            raise SpeechUnavailable("unreachable") from exc
        if hello.get("message_type") != "session_started":
            await self.close()
            raise SpeechUnavailable(hello.get("message_type") or "no_session")
        self.error = None
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        async for message in self.ws:
            if message.type != aiohttp.WSMsgType.TEXT:
                break
            event = json.loads(message.data)
            kind = event.get("message_type")
            if kind == "partial_transcript":
                self.partial = event.get("text", "")
            elif kind == "committed_transcript":
                self._resolve(event.get("text", ""))
            elif kind in self.EMPTY:
                self._resolve("")
            elif kind in self.ERRORS:
                self.error = kind
                break
        self.error = self.error or "closed"
        if self.final and not self.final.done():
            self.final.set_exception(SpeechUnavailable(self.error))

    def _resolve(self, text):
        if self.final and not self.final.done():
            self.final.set_result(text)

    async def _send(self, pcm, commit):
        if self.ws is None or self.ws.closed or self.error:
            raise SpeechUnavailable(self.error or "closed")
        try:
            await self.ws.send_json({"message_type": "input_audio_chunk", "audio_base_64": base64.b64encode(pcm).decode(),
                                     "commit": commit, "sample_rate": audio.RATE})
        except (aiohttp.ClientError, ConnectionError) as exc:
            raise SpeechUnavailable("closed") from exc

    async def push(self, pcm):
        await self._send(pcm, False)

    async def finish(self):
        self.final = asyncio.get_running_loop().create_future()
        try:
            await self._send(b"", True)
            return (await asyncio.wait_for(self.final, self.config.stt_timeout_s)).strip()
        except asyncio.TimeoutError as exc:
            raise SpeechUnavailable("timeout") from exc
        finally:
            self.final, self.partial = None, ""

    async def close(self):
        if self.reader:
            self.reader.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self.reader
        if self.ws and not self.ws.closed:
            await self.ws.close()


class ElevenLabsTts:
    """HTTP streaming per sentence. Leaving the iterator closes the connection and stops the synthesis."""

    name = "elevenlabs"

    def __init__(self, http, config):
        self.http, self.config = http, config
        self.model = config.elevenlabs_tts_model

    async def synthesize(self, text, language):
        voice = (self.config.elevenlabs_voice_id_ky if language == "ky" else "") or self.config.elevenlabs_voice_id
        body = {"text": text, "model_id": self.model}
        if self.model != "eleven_multilingual_v2":  # the only model that rejects this field
            body["language_code"] = language
        timeout = aiohttp.ClientTimeout(total=None, sock_connect=self.config.tts_timeout_s, sock_read=self.config.tts_timeout_s)
        try:
            async with self.http.post(
                f"{self.config.elevenlabs_url}/v1/text-to-speech/{voice}/stream", json=body, timeout=timeout,
                params={"output_format": f"pcm_{audio.RATE}"}, headers={"xi-api-key": self.config.elevenlabs_key},
            ) as response:
                if response.status != 200:
                    raise SpeechUnavailable(_http_code(response.status))
                rest, received = b"", False
                async for chunk in response.content.iter_any():
                    data = rest + chunk
                    whole = len(data) // 2 * 2  # a sample may be split between two network chunks
                    rest = data[whole:]
                    if whole:
                        received = True
                        yield data[:whole]
                if not received:
                    raise SpeechUnavailable("empty_audio")
        except asyncio.TimeoutError as exc:
            raise SpeechUnavailable("timeout") from exc
        except aiohttp.ClientError as exc:
            raise SpeechUnavailable("unreachable") from exc


async def elevenlabs_check(http, config, side):
    """A free authenticated request that also proves that the chosen TTS model exists for this account."""
    try:
        async with http.get(f"{config.elevenlabs_url}/v1/models", headers={"xi-api-key": config.elevenlabs_key},
                            timeout=aiohttp.ClientTimeout(total=8)) as response:
            if response.status != 200:
                return "rejected" if response.status in (401, 403) else "unavailable"
            models = {item.get("model_id") for item in await response.json()}
    except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
        return "unavailable"
    return "ok" if side == "stt" or config.elevenlabs_tts_model in models else "rejected"


# ---- test providers ---------------------------------------------------------------------------

PHRASES = json.loads((Path(__file__).parent / "test_phrases.json").read_text())
PHRASE_BASE_HZ, PHRASE_STEP_HZ = 600, 120
VOICE_HZ = 440


def phrase_frequency(index):
    return PHRASE_BASE_HZ + PHRASE_STEP_HZ * index


class ToneStt:
    """TEST MODE. Not speech recognition: a known tone stands for a known phrase. It proves that audio
    really crossed the media path, because a wrong or missing signal gives no text."""

    name = "test"
    model = "tones"

    def __init__(self):
        self.buffer = bytearray()
        self.partial = ""

    async def connect(self):
        pass

    async def push(self, pcm):
        self.buffer += pcm

    async def finish(self):
        pcm, self.buffer = bytes(self.buffer), bytearray()
        frames = [pcm[i:i + audio.FRAME_BYTES] for i in range(0, len(pcm), audio.FRAME_BYTES)]
        loud = b"".join(f for f in frames if audio.rms(f) > 1000)
        index = round((audio.dominant_frequency(loud) - PHRASE_BASE_HZ) / PHRASE_STEP_HZ) if len(loud) > audio.FRAME_BYTES * 8 else -1
        if not 0 <= index < len(PHRASES) or abs(audio.dominant_frequency(loud) - phrase_frequency(index)) > PHRASE_STEP_HZ / 4:
            return ""
        return PHRASES[index]

    async def close(self):
        pass


class ToneTts:
    """TEST MODE. A 440 Hz tone whose length follows the text, sent in real chunks."""

    name = "test"
    model = "tones"

    async def synthesize(self, text, language):
        pcm = audio.tone(VOICE_HZ, max(400, min(6000, len(text) * 45)))
        for start in range(0, len(pcm), audio.FRAME_BYTES * 5):
            yield pcm[start:start + audio.FRAME_BYTES * 5]
            await asyncio.sleep(0)


# ---- chains ----------------------------------------------------------------------------------

def _stt(name, http, config, languages):
    return ElevenLabsStt(http, config, languages) if name == "elevenlabs" else ToneStt() if name == "test" else None


def _tts(name, http, config):
    return ElevenLabsTts(http, config) if name == "elevenlabs" else ToneTts() if name == "test" else None


class SttChain:
    """The phrase in progress is kept, so a dropped connection or a backup provider hears it from the start."""

    def __init__(self, http, config, languages=(), on_error=None, providers=None):
        self.make = providers or [
            (lambda n=n: _stt(n, http, config, languages)) for n in (config.stt, config.stt_fallback) if n != "none"
        ]
        self.on_error = on_error or (lambda side, code: None)
        self.session = None
        self.index = 0
        self.phrase = bytearray()
        self.seconds = 0.0

    @property
    def partial(self):
        return self.session.partial if self.session else ""

    @property
    def provider(self):
        return f"{self.session.name}:{self.session.model}" if self.session else ""

    async def open(self):
        while self.index < len(self.make):
            candidate = self.make[self.index]()
            try:
                await candidate.connect()
                self.session = candidate
                return
            except SpeechUnavailable as exc:
                self.on_error("stt", exc.code)
                self.index += 1
        raise SpeechUnavailable("no_provider")

    async def _recover(self, code):
        """One reconnect to the same provider, then the next one in the chain."""
        self.on_error("stt", code)
        if self.session:
            await self.session.close()
            self.session = None
        await self.open()
        if self.phrase:
            await self.session.push(bytes(self.phrase))

    async def push(self, pcm):
        self.phrase += pcm
        self.seconds += len(pcm) / 2 / audio.RATE
        if self.session is None:
            await self.open()
            pcm = bytes(self.phrase)
        try:
            await self.session.push(pcm)
        except SpeechUnavailable as exc:
            await self._recover(exc.code)

    async def finish(self):
        try:
            for attempt in range(2 * len(self.make)):
                try:
                    if self.session is None:
                        raise SpeechUnavailable("closed")
                    return await self.session.finish()
                except SpeechUnavailable as exc:
                    if attempt % 2:
                        self.index += 1  # the reconnect did not help
                    await self._recover(exc.code)
            raise SpeechUnavailable("no_provider")
        finally:
            self.phrase = bytearray()

    async def close(self):
        if self.session:
            await self.session.close()
            self.session = None


class TtsChain:
    def __init__(self, http, config, on_error=None, providers=None):
        self.providers = providers or [p for p in (_tts(config.tts, http, config), _tts(config.tts_fallback, http, config)) if p]
        self.on_error = on_error or (lambda side, code: None)
        self.characters = 0
        self.index = 0

    @property
    def provider(self):
        active = self.providers[min(self.index, len(self.providers) - 1)] if self.providers else None
        return f"{active.name}:{active.model}" if active else ""

    async def synthesize(self, text, language):
        """Switches provider only before the first sound: two voices in one sentence are worse than a short one."""
        self.characters += len(text)
        while self.index < len(self.providers):
            started = False
            stream = self.providers[self.index].synthesize(text, language)
            try:
                async for chunk in stream:
                    started = True
                    yield chunk
                return
            except SpeechUnavailable as exc:
                self.on_error("tts", exc.code)
                if started:
                    return
                self.index += 1
            finally:
                await stream.aclose()
        raise SpeechUnavailable("no_provider")
