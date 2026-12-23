"""OpenAI Realtime as an alternative engine (VOICE_ENGINE=openai_realtime): speech in, speech out.

Django stays in charge: instructions and functions come from `/context/`, every function runs through `/tools/`
with the same checks and idempotency as in the cascade. Known limits, by design of speech-to-speech:
the reply is spoken before it can be checked, so the server price guard does not apply to the words themselves,
and Kyrgyz has to be measured on real calls. That is why the cascade is the default."""

import asyncio
import base64
import contextlib
import json
import logging
import time
import uuid

import aiohttp
from livekit import rtc

from . import audio
from .speech import SpeechUnavailable

log = logging.getLogger("voice.realtime")
API_RATE = 24000  # the only PCM rate of the Realtime API


async def openai_check(http, config):
    """Free request: does the key work, and is the model available to it?"""
    base = config.openai_url.replace("ws", "http", 1).rsplit("/realtime", 1)[0]
    try:
        async with http.get(f"{base}/models/{config.openai_model}", headers={"Authorization": f"Bearer {config.openai_key}"},
                            timeout=aiohttp.ClientTimeout(total=8)) as response:
            return "ok" if response.status == 200 else "rejected" if response.status in (401, 403, 404) else "unavailable"
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return "unavailable"


def session_update(config, context):
    return {"type": "session.update", "session": {
        "type": "realtime", "model": config.openai_model, "output_modalities": ["audio"], "instructions": context["instructions"],
        "audio": {
            "input": {
                "format": {"type": "audio/pcm", "rate": API_RATE},
                "transcription": {"model": config.openai_transcribe_model},
                "turn_detection": {"type": "server_vad", "silence_duration_ms": config.endpoint_silence_ms, "interrupt_response": True},
            },
            "output": {"format": {"type": "audio/pcm", "rate": API_RATE}, "voice": config.openai_voice},
        },
        "tools": [{"type": "function", "name": t["name"], "description": t["description"], "parameters": t["input_schema"]}
                  for t in context["tools"]],
        "tool_choice": "auto",
    }}


class RealtimeDialogue:
    """Replaces listening-by-phrase and turns of CallSession; transfer, records and ending are shared."""

    def __init__(self, session):
        self.s = session
        self.up = rtc.AudioResampler(audio.RATE, API_RATE)
        self.down = rtc.AudioResampler(API_RATE, audio.RATE)
        self.playing = asyncio.Queue()
        self.item = None  # (item id, position on the call timeline where it started)
        self.speech_stopped_at = None
        self.transfer = None
        self.instance = uuid.uuid4().hex[:8]

    async def run(self, resumed):
        s = self.s
        s.usage.update(realtimeInputTokens=0, realtimeOutputTokens=0)
        try:
            context = await asyncio.to_thread(s.client.call_action, s.route["callId"], s.route["sessionToken"], "context")
            async with s.http.ws_connect(s.config.openai_url, params={"model": s.config.openai_model}, heartbeat=15,
                                         headers={"Authorization": f"Bearer {s.config.openai_key}"}) as ws:
                self.ws = ws
                await ws.send_json(session_update(s.config, context))
                greeting = "Извинись за обрыв связи и попроси повторить." if resumed else (
                    f"Поздоровайся дословно этой фразой и ничего не добавляй: «{s.route.get('greeting') or 'Здравствуйте.'}»")
                await ws.send_json({"type": "response.create", "response": {"instructions": greeting}})
                tasks = [asyncio.create_task(self._send_audio()), asyncio.create_task(self._play()), asyncio.create_task(self._read())]
                try:
                    done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for task in done:
                        task.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
        except (aiohttp.ClientError, SpeechUnavailable, asyncio.TimeoutError) as exc:
            s.on_error("realtime", type(exc).__name__)
            log.warning("realtime unavailable error=%s", type(exc).__name__)
        if self.transfer:
            if await s._transfer(self.transfer):
                return s.finished
            # The person did not answer. The model has no memory of the call any more: close with the saved callback.
            return await s._end("call.ended", "transfer_no_answer")
        return await s._give_up("ai_unavailable")

    async def _send_audio(self):
        while True:
            _, pcm = await self.s.to_stt.get()
            for frame in self.up.push(rtc.AudioFrame(pcm, audio.RATE, 1, len(pcm) // 2)):
                await self.ws.send_json({"type": "input_audio_buffer.append", "audio": base64.b64encode(bytes(frame.data)).decode()})

    async def _play(self):
        s = self.s
        while True:
            pcm = await self.playing.get()
            s.play_cursor = max(s.play_cursor, s._sample())
            for start in range(0, len(pcm), audio.FRAME_BYTES * 5):
                piece = pcm[start:start + audio.FRAME_BYTES * 5]
                await s.media.play(piece)
                if s.recorder:
                    s.recorder.write(1, s.play_cursor, piece)
                s.play_cursor += len(piece) // 2

    async def _interrupt(self):
        s = self.s
        while not self.playing.empty():
            self.playing.get_nowait()
        if s.media.queued_ms() > 0:
            s.media.stop_playing()
            if s.recorder:
                s.recorder.cut(1, s._sample())
            if self.item:  # tell the model how much of its reply was really heard
                await self.ws.send_json({"type": "conversation.item.truncate", "item_id": self.item[0], "content_index": 0,
                                         "audio_end_ms": max(0, s.now_ms() - self.item[1])})
        s.play_cursor = s._sample()

    async def _read(self):
        s = self.s
        async for message in self.ws:
            if message.type != aiohttp.WSMsgType.TEXT:
                break
            event = json.loads(message.data)
            kind = event.get("type")
            if kind == "response.output_audio.delta":
                if not self.item or self.item[0] != event["item_id"]:
                    self.item = (event["item_id"], s.now_ms())
                for frame in self.down.push(rtc.AudioFrame(base64.b64decode(event["delta"]), API_RATE, 1, len(base64.b64decode(event["delta"])) // 2)):
                    self.playing.put_nowait(bytes(frame.data))
            elif kind == "input_audio_buffer.speech_started":
                await self._interrupt()
            elif kind == "conversation.item.input_audio_transcription.completed":
                s.report_line("caller", event.get("transcript", "").strip(), s.now_ms(), s.now_ms())
            elif kind == "response.output_audio_transcript.done":
                start = self.item[1] if self.item else s.now_ms()
                s.report_line("ai", event.get("transcript", "").strip(), start, s.now_ms())
            elif kind == "response.done":
                if await self._response_done(event["response"]):
                    return
            elif kind == "error":
                code = (event.get("error") or {}).get("code") or "error"
                s.on_error("realtime", str(code)[:40])
                log.warning("realtime error code=%s", code)
        raise SpeechUnavailable("closed")

    async def _response_done(self, response):
        """Runs requested functions. Returns True when the call goes to a person."""
        s = self.s
        usage = response.get("usage") or {}
        s.usage["realtimeInputTokens"] += int(usage.get("input_tokens") or 0)
        s.usage["realtimeOutputTokens"] += int(usage.get("output_tokens") or 0)
        if response.get("status") == "failed":
            raise SpeechUnavailable("response_failed")
        calls = [item for item in response.get("output", []) if item.get("type") == "function_call"]
        for call in calls:
            with contextlib.suppress(json.JSONDecodeError):
                call["parsed"] = json.loads(call.get("arguments") or "{}")
            answer = await asyncio.to_thread(s.client.call_action, s.route["callId"], s.route["sessionToken"], "tools", {
                "turnId": f"rt-{call['call_id']}"[:80], "name": call["name"], "args": call.get("parsed", {})})
            if answer["result"].get("leadId"):
                s.lead_created = True
            self.transfer = self.transfer or answer.get("transfer")
            await self.ws.send_json({"type": "conversation.item.create", "item": {
                "type": "function_call_output", "call_id": call["call_id"], "output": json.dumps(answer["result"], ensure_ascii=False)}})
        if self.transfer:
            deadline = time.monotonic() + 5
            while (not self.playing.empty() or s.media.queued_ms() > 0) and time.monotonic() < deadline:
                await asyncio.sleep(0.05)
            return True
        if calls:
            await self.ws.send_json({"type": "response.create"})
        return False
