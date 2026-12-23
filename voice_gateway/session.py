"""One live call: listen, understand through Django, answer, hand over to a person, and leave a full record.

Three small loops share the call. `_listen` turns audio frames into phrases and stops the AI voice when the
caller speaks. `_transcribe` feeds the speech recogniser in order. `_converse` runs turns one after another.
Django decides everything about the business; this file decides only when to speak and when to be silent."""

import asyncio
import contextlib
import logging
import re
import time
import uuid
from dataclasses import dataclass, field

from . import audio
from .client import GatewayError
from .config import provider_problem
from .media import CallMedia, MediaError, call_info, mask
from .runtime import NO_PROMISE_MESSAGE, CallJournal
from .speech import SpeechUnavailable, SttChain, TtsChain, text_language

log = logging.getLogger("voice.session")

PREROLL_FRAMES = 15  # 300 ms before the detector fires, so that the first syllable is not lost
START_FRAMES = 3
MIN_PHRASE_MS = 120
HEARTBEAT_S = 30
CLOSE_TO_END_MS = 3000
LINES = {
    "ru": {
        "resumed": "Извините, связь прервалась. Повторите, пожалуйста, последнюю фразу.",
        "silence": ["Вы на линии? Я вас слушаю.", "Не слышу вас. Если вопрос остался, скажите, пожалуйста."],
        "silence_end": "К сожалению, вас не слышно. Перезвоните, пожалуйста. До свидания.",
        "backend": "Извините, сейчас не могу ответить. Перезвоните, пожалуйста, позже.",
        "no_promise": NO_PROMISE_MESSAGE,
        "greeting": "Здравствуйте.",
    },
    "ky": {
        "resumed": "Кечиресиз, байланыш үзүлүп кетти. Акыркы сөзүңүздү кайталап коюңузчу.",
        "silence": ["Линиядасызбы? Мен сизди угуп жатам.", "Сизди укпай жатам. Сурооңуз болсо, айтыңызчы."],
        "silence_end": "Тилекке каршы, сиз угулбай жатасыз. Кайра чалып коюңуз. Жакшы калыңыз.",
        "backend": "Кечиресиз, азыр жооп бере албайм. Кийинчерээк кайра чалып коюңуз.",
        "no_promise": "Азыр баары бош эмес. Мен сурооңузду жеткирем.",
        "greeting": "Саламатсызбы.",
    },
}
_GOODBYE = re.compile(r"до свидани|всего добр|всего хорош|жакшы кал|кош бол|көрүшкөнчө", re.IGNORECASE)
_SPLIT = re.compile(r"(?<=[.!?…])\s+")


@dataclass
class Phrase:
    """What the caller said, or an event that takes its place in the queue."""

    kind: str = "speech"  # speech | text | failed
    text: str = ""
    start_ms: int = 0
    end_ms: int = 0
    ended_at: float = 0.0  # monotonic time of the last voiced frame: the zero point of the answer delay
    stt_ms: int | None = None
    code: str = ""


@dataclass
class Speech:
    """One continuous utterance of the AI."""

    pieces: list = field(default_factory=list)  # (text, start_ms, end_ms)
    start_ms: int | None = None
    end_ms: int = 0
    first_audio_at: float | None = None
    interrupted: bool = False
    stop_ms: int | None = None

    def heard(self):
        """The words that were really played. A cut sentence is measured by its share of the sound."""
        if not self.interrupted:
            return " ".join(p[0] for p in self.pieces)
        out = []
        for text, start, end in self.pieces:
            if self.end_ms >= end:
                out.append(text)
            elif self.end_ms > start:
                words = text.split()
                count = int(len(words) * (self.end_ms - start) / max(end - start, len(text) * 55))
                if count:
                    out.append(" ".join(words[:count]) + "…")
        return " ".join(out)


class CallSession:
    def __init__(self, config, client, outbox, server, http, room_name, on_error=None, media=None, stt=None, tts=None):
        self.config, self.client, self.outbox, self.server, self.http = config, client, outbox, server, http
        self.room_name = room_name
        self.media = media or CallMedia(config, room_name)
        self.on_error = on_error or (lambda side, code: None)
        self.stt_factory, self.tts_factory = stt, tts
        self.stt = self.tts = self.journal = self.route = self.recorder = None
        self.external_id = ""
        self.languages = ["ru"]
        self.language = None
        self.t0 = time.monotonic()
        self.mode = "ai"  # ai | dialing | staff
        self.phrases = asyncio.Queue()
        self.to_stt = asyncio.Queue()
        self.in_speech = False
        self.ai_speaking = False
        self.interrupt_at = None
        self.voice_started = 0.0
        self.last_activity = time.monotonic()
        self.play_cursor = 0
        self.frame_cursor = None
        self.lead_created = False
        self.transfers = set()
        self.finished = None
        self.closing = asyncio.Event()
        self.tasks = []
        self.background = set()
        self.usage = {}

    # ---- time and records ---------------------------------------------------------------

    def now_ms(self):
        return int((time.monotonic() - self.t0) * 1000)

    def _sample(self):
        return int((time.monotonic() - self.t0) * audio.RATE)

    def _spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.background.add(task)
        task.add_done_callback(self.background.discard)
        return task

    async def _flush(self):
        """Sends this call's queue. An unreachable Django is normal here: the worker keeps retrying."""
        return await asyncio.to_thread(self.journal.flush)

    def event(self, kind, payload=None):
        self.journal.queue_event(kind, payload)
        self._spawn(self._flush())
        log.info("call %s -> %s %s", self.external_id, kind, (payload or {}).get("reason", ""))

    def report(self, items):
        self.journal.queue_report(items)
        self._spawn(self._flush())

    def report_line(self, speaker, text, start_ms, end_ms, interrupted=False):
        if text:
            self.report([{"type": "line", "id": f"{self.external_id}:{uuid.uuid4().hex[:12]}", "speaker": speaker,
                          "text": text, "startMs": start_ms, "endMs": end_ms, "interrupted": interrupted}])

    # ---- life of the call ------------------------------------------------------------------

    async def run(self):
        """Returns {"status": ..., "reason": ...}. The line is always released, whatever happens inside."""
        try:
            caller = await self.media.join()
            info = call_info(caller, self.config.trunk_id, self.config.country_code)
            self.external_id = info["external_id"]
            if not self.external_id or not info["dialed"]:
                return await self._refuse("no_sip_metadata")
            log.info("call %s incoming caller=%s dialed=%s", self.external_id, mask(info["caller"]), mask(info["dialed"]))
            self.route = info.get("route") or await self._admit(info)
            if not self.route.get("allowed"):
                return await self._refuse(self.route.get("reason", "refused"))
            self.journal = CallJournal(self.client, self.outbox, self.external_id)
            self.journal.adopt(self.route)
            self.languages = self.route.get("languages") or ["ru"]
            return await self._serve()
        except MediaError as exc:
            log.warning("call %s media error %s", self.external_id or self.room_name, exc)
            return await self._end("call.failed", str(exc))
        except asyncio.CancelledError:
            await asyncio.shield(self._end("call.failed", "gateway_shutdown"))
            raise
        except Exception:
            log.exception("call %s crashed", self.external_id or self.room_name)
            return await self._end("call.failed", "worker_error")
        finally:
            await self._cleanup()

    async def _admit(self, info):
        for attempt in range(3):
            try:
                return await asyncio.to_thread(self.client.route, info["trunk_id"], info["dialed"], info["caller"], self.external_id)
            except GatewayError as exc:
                if exc.status < 500 and exc.status != 429:
                    return {"allowed": False, "reason": f"route_http_{exc.status}"}
            except Exception as exc:
                log.warning("route attempt failed error=%s", type(exc).__name__)
            await asyncio.sleep(0.4 * (attempt + 1))
        return {"allowed": False, "reason": "backend_unavailable"}

    async def _refuse(self, reason):
        """Nobody picked up: the caller gets a SIP refusal and pays nothing. The PBX may route the call further."""
        log.info("call %s refused reason=%s", self.external_id, reason)
        self.finished = {"status": "refused", "reason": reason}
        await self.server.close_room(self.room_name)
        return self.finished

    async def _serve(self):
        resumed = bool(self.route.get("resumed")) and self.route.get("state") in {"active", "transferring"}
        if not resumed:
            self.event("call.connecting")
        if not (self.tts_factory or self.stt_factory) and (provider_problem(self.config, "tts") or provider_problem(self.config, "stt")):
            # Without speech the caller would only hear silence: refuse before the answer, the PBX may ring somebody.
            return await self._end("call.failed", "speech_not_configured", outcome="missed")
        self.tts = self.tts_factory or TtsChain(self.http, self.config, self.on_error)
        self.stt = self.stt_factory or SttChain(self.http, self.config, self.languages, self.on_error)
        if not await self.media.answer():
            return await self._end("call.ended", "client", outcome="missed")
        self.last_activity = time.monotonic()
        # After a restart the call keeps its timeline: the transcript and the audio go on from the same place.
        self.t0 = self.last_activity - (int(self.route.get("elapsedMs") or 0) / 1000 if resumed else 0)
        if self.route.get("recordingEnabled"):
            self.recorder = audio.StereoRecorder(
                self.config.recordings_dir, re.sub(r"[^A-Za-z0-9_-]", "_", self.external_id),
                {"companyId": self.route["companyId"], "externalCallId": self.external_id, "closed": False},
            )
        if not resumed or self.route.get("state") == "transferring":
            self.event("call.active")
        self.tasks = [asyncio.create_task(self._listen()), asyncio.create_task(self._heartbeat())]
        if self.config.engine == "openai_realtime":
            from .realtime import RealtimeDialogue

            main = asyncio.create_task(RealtimeDialogue(self).run(resumed))
        else:
            self.tasks += [asyncio.create_task(self._transcribe()), asyncio.create_task(self._dial_pad())]
            main = asyncio.create_task(self._converse(resumed))
        gone = asyncio.create_task(self.media.caller_gone.wait())
        limit = max(30.0, float(self.route.get("maxCallSeconds") or 600) - (time.monotonic() - self.t0))
        done, _ = await asyncio.wait({main, gone}, timeout=limit, return_when=asyncio.FIRST_COMPLETED)
        if main in done:
            gone.cancel()
            error = main.exception()
            if error:
                raise error
            return self.finished or await self._end("call.ended", "normal")
        if gone in done:
            if self.mode == "dialing":
                await asyncio.wait({main}, timeout=5)  # the transfer notices it too and cancels the second leg
            main.cancel()
            await asyncio.gather(main, return_exceptions=True)
            if self.finished:
                return self.finished
            reason = self.media.disconnect_reason or "client"
            return await self._end("call.ended" if reason == "client" else "call.failed", reason)
        gone.cancel()
        if self.mode == "staff":
            return await self._until_staff_ends()  # people may talk as long as they wish
        main.cancel()
        await asyncio.gather(main, return_exceptions=True)
        self.media.stop_playing()
        return await self._give_up("duration", transfer=False, event="call.ended")

    async def _heartbeat(self):
        while True:
            await asyncio.sleep(HEARTBEAT_S)
            with contextlib.suppress(Exception):  # Django may be down: the lease survives several beats
                await asyncio.to_thread(self.client.call_action, self.route["callId"], self.route["sessionToken"], "heartbeat")

    async def _end(self, kind, reason, outcome=None):
        """The single exit: totals, the terminal event, then hanging up."""
        if self.finished:
            return self.finished
        status = "failed" if kind == "call.failed" else "ended"
        self.finished = {"status": status, "reason": reason, "outcome": outcome}
        self.closing.set()
        if self.route and self.route.get("allowed") and self.journal:
            self.usage["sttSeconds"] = round(getattr(self.stt, "seconds", 0) or 0)
            self.usage["ttsCharacters"] = getattr(self.tts, "characters", 0) or 0
            self.journal.queue_report([{"type": "usage", "usage": self.usage, "providers": {
                "engine": self.config.engine, "stt": getattr(self.stt, "provider", ""), "tts": getattr(self.tts, "provider", "")}}])
            self.journal.queue_event(kind, {"reason": reason, "outcome": outcome or (
                "lead_created" if self.lead_created else "dropped" if status == "failed" else "no_result")})
        log.info("call %s finished status=%s reason=%s", self.external_id, status, reason)
        await self.server.close_room(self.room_name)
        return self.finished

    async def _cleanup(self):
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        if self.stt:
            await self.stt.close()
        with contextlib.suppress(Exception):
            await self.media.leave()
        if self.recorder:
            self.recorder.close()
        if self.journal:
            with contextlib.suppress(Exception):
                await self._flush()
        if self.background:
            await asyncio.wait(self.background, timeout=5)

    # ---- hearing ------------------------------------------------------------------------------

    def _record_frame(self, channel, pcm):
        if not self.recorder:
            return
        now = self._sample()
        if channel == 1:  # a staff member speaks on the right channel instead of the AI
            self.play_cursor = now if now - self.play_cursor > audio.RATE // 2 else self.play_cursor
            self.recorder.write(1, self.play_cursor, pcm)
            self.play_cursor += len(pcm) // 2
            return
        if self.frame_cursor is None or now - self.frame_cursor > audio.RATE // 2:
            self.frame_cursor = now  # a gap in the stream stays a gap in the file
        self.recorder.write(0, self.frame_cursor, pcm)
        self.frame_cursor += len(pcm) // 2

    async def _listen(self):
        vad = audio.make_vad(self.config.vad)
        preroll, run, silent, voiced_frames, last_voice = [], 0, 0, 0, 0.0
        started_ms = 0
        while True:
            channel, pcm = await self.media.frames.get()
            self._record_frame(channel, pcm)
            if channel != 0 or self.mode != "ai" or len(pcm) != audio.FRAME_BYTES:
                if self.in_speech:
                    self.in_speech = False
                    # Close the phrase, or its beginning would be glued to the next one after the transfer.
                    self.to_stt.put_nowait(("end", Phrase(code="noise")))
                    preroll, run, silent, voiced_frames, last_voice = [], 0, 0, 0, 0.0
                continue
            if self.config.engine == "openai_realtime":
                self.to_stt.put_nowait(("audio", pcm))
                continue
            voiced = vad(pcm)
            if not self.in_speech:
                preroll = [*preroll[-(PREROLL_FRAMES - 1):], pcm]
                if voiced and run == 0:
                    self.voice_started = time.monotonic()
                run = run + 1 if voiced else 0
                # While the AI talks, a short sound is not an interruption; a syllable is.
                needed = max(START_FRAMES, self.config.barge_in_ms // audio.FRAME_MS) if self.ai_speaking else START_FRAMES
                if run < needed:
                    continue
                self.in_speech, silent = True, 0
                started_ms = max(0, self.now_ms() - run * audio.FRAME_MS)
                if self.ai_speaking:
                    self.interrupt_at = time.monotonic()
                    self.media.stop_playing()
                self.to_stt.put_nowait(("audio", b"".join(preroll)))
                voiced_frames, preroll, run = run, [], 0
                last_voice = time.monotonic()
                continue
            self.to_stt.put_nowait(("audio", pcm))
            if voiced:
                silent, last_voice = 0, time.monotonic()
                voiced_frames += 1
                continue
            silent += audio.FRAME_MS
            if silent < endpoint(self):
                continue
            self.in_speech = False
            self.last_activity = time.monotonic()
            phrase = Phrase(start_ms=started_ms, end_ms=max(started_ms, self.now_ms() - silent), ended_at=last_voice)
            phrase.code = "" if voiced_frames * audio.FRAME_MS >= MIN_PHRASE_MS else "noise"
            self.to_stt.put_nowait(("end", phrase))

    async def _transcribe(self):
        with contextlib.suppress(SpeechUnavailable):
            await self.stt.open()  # connect during the greeting, not while the first phrase is waiting
        while True:
            kind, value = await self.to_stt.get()
            try:
                if kind == "audio":
                    await self.stt.push(value)
                    continue
                committed = time.monotonic()
                value.text = await self.stt.finish()
                value.stt_ms = int((time.monotonic() - committed) * 1000)
                self.phrases.put_nowait(value)
            except SpeechUnavailable as exc:
                log.warning("call %s stt unavailable code=%s", self.external_id, exc.code)
                self.phrases.put_nowait(Phrase(kind="failed", code="stt_unavailable"))
                return

    async def _dial_pad(self):
        """Digits from the keypad: 0 calls a person, a number ends with # or a pause."""
        digits = ""
        while True:
            try:
                digit = await asyncio.wait_for(self.media.dtmf.get(), 2.5 if digits else None)
            except asyncio.TimeoutError:
                digit = "#"
            self.last_activity = time.monotonic()
            if digit in "0123456789":
                digits += digit
                continue
            if digits == "0":
                self.phrases.put_nowait(Phrase(kind="text", text="Соедините с оператором", start_ms=self.now_ms(), end_ms=self.now_ms(), ended_at=time.monotonic()))
            elif digits:
                number = f"+{digits}" if len(digits) >= 11 else digits
                self.phrases.put_nowait(Phrase(kind="text", text=f"Номер с клавиатуры: {number}", start_ms=self.now_ms(), end_ms=self.now_ms(), ended_at=time.monotonic()))
            digits = ""

    # ---- speaking -------------------------------------------------------------------------------

    async def _speak(self, source):
        """Plays sentences as they arrive. Stops within one frame when the caller starts to talk."""
        speech = Speech()
        self.interrupt_at = None
        if self.in_speech:
            speech.interrupted, speech.start_ms, speech.end_ms = True, self.now_ms(), self.now_ms()
            async for text in _texts(source):
                speech.pieces.append((text, speech.end_ms, speech.end_ms + 1))
            return speech
        self.ai_speaking = True
        try:
            async for text in _texts(source):
                if self.interrupt_at:
                    speech.pieces.append((text, self.now_ms() + 1, self.now_ms() + 2))
                    continue
                self.play_cursor = max(self.play_cursor, self._sample())
                begin = self.play_cursor
                stream = self.tts.synthesize(text, text_language(text, self.languages))
                try:
                    async for chunk in stream:
                        for start in range(0, len(chunk), audio.FRAME_BYTES * 5):
                            if self.interrupt_at:
                                break
                            await self._play(chunk[start:start + audio.FRAME_BYTES * 5], speech)
                        if self.interrupt_at:
                            break
                finally:
                    await stream.aclose()
                speech.pieces.append((text, begin * 1000 // audio.RATE, self.play_cursor * 1000 // audio.RATE))
            while not self.interrupt_at and self.media.queued_ms() > 0:
                await asyncio.sleep(audio.FRAME_MS / 1000)
        finally:
            self.ai_speaking = False
            self.last_activity = time.monotonic()
        speech.end_ms = self.now_ms()
        if self.interrupt_at:
            self.media.stop_playing()
            speech.interrupted = True
            speech.end_ms = int((self.interrupt_at - self.t0) * 1000)
            speech.stop_ms = int((self.interrupt_at - self.voice_started) * 1000)
            if self.recorder:
                self.recorder.cut(1, speech.end_ms * audio.RATE // 1000)
            self.play_cursor = self._sample()
        speech.start_ms = speech.end_ms if speech.start_ms is None else speech.start_ms
        return speech

    async def _play(self, pcm, speech):
        await self.media.play(pcm)
        if speech.first_audio_at is None:
            speech.first_audio_at = time.monotonic()
            speech.start_ms = self.now_ms()
        if self.recorder and not self.interrupt_at:
            self.recorder.write(1, self.play_cursor, pcm)
        self.play_cursor += len(pcm) // 2

    def line(self, key):
        """A service phrase in the language the caller speaks; before the first word, in the company's language."""
        language = self.language or (self.languages[0] if self.languages else "ru")
        return LINES.get(language, LINES["ru"])[key]

    async def say(self, text):
        """A fixed phrase: greeting, a prompt, a saved result. It goes to the transcript as a service line."""
        if not text:
            return None
        speech = await self._speak([text])
        self.report_line("ai", speech.heard(), speech.start_ms, speech.end_ms, speech.interrupted)
        return speech

    # ---- conversation -------------------------------------------------------------------------------

    async def _converse(self, resumed):
        try:
            await self.say(self.line("resumed") if resumed else self.route.get("greeting") or self.line("greeting"))
            prompts, unsaid = 0, []
            while not self.finished:
                phrase = await self._next_phrase()
                if phrase is None:
                    if prompts == len(self.line("silence")):
                        await self.say(self.line("silence_end"))
                        return await self._end("call.ended", "silence")
                    await self.say(self.line("silence")[prompts])
                    prompts += 1
                    continue
                if phrase.kind == "failed":
                    return await self._give_up(phrase.code)
                if not phrase.text or phrase.code == "noise":
                    # A cough stopped the AI: it finishes what it was saying instead of falling silent.
                    if unsaid and self.phrases.empty() and not self.in_speech:
                        speech = await self._speak(unsaid)
                        self.report_line("ai", speech.heard(), speech.start_ms, speech.end_ms, speech.interrupted)
                        unsaid = _rest(speech) if speech.interrupted else []
                    continue
                prompts = 0
                self.language = text_language(phrase.text, self.languages)
                unsaid = await self._turn(phrase)
                if not self.finished and _GOODBYE.search(phrase.text) and await self._quiet(CLOSE_TO_END_MS):
                    return await self._end("call.ended", "goodbye")
        except SpeechUnavailable as exc:
            log.warning("call %s tts unavailable code=%s", self.external_id, exc.code)
            return await self._give_up("tts_unavailable")

    async def _next_phrase(self):
        """The next phrase, or None after a long silence of both sides."""
        while True:
            left = self.config.silence_prompt_s - (time.monotonic() - self.last_activity)
            if left <= 0 and not self.in_speech:
                return None
            try:
                return await asyncio.wait_for(self.phrases.get(), max(0.1, left) if not self.in_speech else 0.5)
            except asyncio.TimeoutError:
                continue

    async def _quiet(self, ms):
        deadline = time.monotonic() + ms / 1000
        while time.monotonic() < deadline:
            if self.in_speech or not self.phrases.empty():
                return False
            await asyncio.sleep(0.05)
        return True

    async def _turn(self, phrase):
        turn = _Turn(self, phrase)
        speech, reply, problem = await turn.run()
        if reply:
            self.report([turn.record(speech, reply)])
            self.lead_created = self.lead_created or bool(reply.get("lead"))
            transfer = reply.get("transfer")
            if transfer and transfer["transferId"] not in self.transfers:
                await self._transfer(transfer)
                return []
            return _rest(speech) if speech.interrupted else []
        if problem == "call_finished":
            await self._end("call.ended", "closed_by_server")
        elif problem == "backend_unavailable":
            await self.say(self.line("backend"))
            await self._end("call.failed", problem)
        else:
            await self._give_up(problem)
        return []

    async def _give_up(self, reason, transfer=True, event="call.failed"):
        """The AI cannot go on: a person, or a callback that Django has really saved, or an honest goodbye."""
        try:
            saved = await asyncio.to_thread(self.client.call_action, self.route["callId"], self.route["sessionToken"],
                                            "fallback", {"reason": reason, "transfer": transfer})
        except Exception as exc:
            log.warning("fallback request failed error=%s", type(exc).__name__)
            saved = {"message": self.line("backend")}
        self.lead_created = self.lead_created or bool(saved.get("leadNumber"))
        with contextlib.suppress(SpeechUnavailable):  # without TTS the person or the callback still works
            message = saved.get("message")
            if saved.get("needsPhone"):
                message = self.line("backend")  # nobody will hear the number: do not ask for it
            await self.say(message)
        if saved.get("transfer") and await self._transfer(saved["transfer"], last=True):
            return self.finished
        return await self._end(event, reason)

    # ---- a person ------------------------------------------------------------------------------------

    async def _transfer(self, transfer, last=False):
        """Returns True when a staff member answered. The AI is silent from the first ring to the end."""
        self.transfers.add(transfer["transferId"])
        self.mode = "dialing"
        self.event("call.transferring", {"transferId": transfer["transferId"]})
        dial = asyncio.create_task(self.server.dial(self.room_name, transfer["targetE164"], int(transfer.get("timeoutS", 20))))
        gone = asyncio.create_task(self.media.caller_gone.wait())
        started = time.monotonic()
        try:
            await asyncio.wait({dial, gone}, return_when=asyncio.FIRST_COMPLETED)
            if not dial.done():
                dial.cancel()
                await asyncio.gather(dial, return_exceptions=True)
                self.journal.queue_transfer_result(transfer["transferId"], "failed", int((time.monotonic() - started) * 1000))
                await self._end("call.ended", "client_left_transfer")
                return False
        except asyncio.CancelledError:
            dial.cancel()
            await asyncio.gather(dial, return_exceptions=True)
            raise
        finally:
            gone.cancel()
        outcome = dial.result()
        log.info("call %s transfer result=%s wait=%sms %s", self.external_id, outcome["result"], outcome["waitMs"], outcome["reason"])
        message_id = self.journal.queue_transfer_result(transfer["transferId"], outcome["result"], outcome["waitMs"])
        if outcome["result"] == "answered":
            self.mode = "staff"
            self.media.staff_identity = outcome["identity"]
            self._spawn(self._flush())
            await self._until_staff_ends()
            return True
        # Not answered: the caller hears only what Django has saved (TEL 18).
        reply = {}
        with contextlib.suppress(Exception):
            reply = (await self._flush()).get(message_id) or {}
            if not reply:  # the background sender was faster and took the answer: the endpoint repeats it safely
                reply = await asyncio.to_thread(
                    self.client.call_action, self.route["callId"], self.route["sessionToken"], "transfer-result",
                    {"transferId": transfer["transferId"], "result": outcome["result"], "waitMs": outcome["waitMs"]})
        self.lead_created = self.lead_created or bool(reply.get("leadNumber"))
        self._drop_heard()
        self.mode = "ai"
        self.event("call.active")
        with contextlib.suppress(SpeechUnavailable):
            await self.say(reply.get("message") or self.line("no_promise"))
        return False

    async def _until_staff_ends(self):
        waits = [asyncio.create_task(e.wait()) for e in (self.media.staff_gone, self.media.caller_gone)]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for wait in waits:
                wait.cancel()
        return await self._end("call.ended", "client" if self.media.caller_gone.is_set() else "staff", outcome="transferred")

    def _drop_heard(self):
        """Words said during the ringing were meant for nobody."""
        while not self.phrases.empty():
            self.phrases.get_nowait()
        self.last_activity = time.monotonic()

    async def shutdown(self):
        """The worker is stopping and this call has outlived the drain period."""
        if not self.finished:
            await self._end("call.failed", "gateway_shutdown")


def endpoint(session):
    return audio.endpoint_delay_ms(session.stt.partial, session.config.endpoint_silence_ms,
                                   session.config.endpoint_unsure_ms, session.config.endpoint_silence_max_ms)


def _rest(speech):
    return [text for text, _, end in speech.pieces if end > speech.end_ms]


async def _texts(source):
    if isinstance(source, list):
        for text in source:
            for part in _SPLIT.split(text.strip()):
                if part:
                    yield part
    else:
        async for text in source:
            for part in _SPLIT.split(text.strip()):
                if part:
                    yield part


class _Turn:
    """One phrase of the caller: request to Django with retries, streamed answer, and measured times."""

    def __init__(self, session, phrase):
        self.session, self.phrase = session, phrase
        self.turn_id = f"v-{uuid.uuid4().hex}"  # the same for every retry of this phrase
        self.pieces = asyncio.Queue()
        self.said = []
        self.sent_at = self.first_piece_at = None
        self.reply, self.problem = None, None

    async def run(self):
        self.sent_at = time.monotonic()
        request = asyncio.create_task(self._request())
        try:
            speech = await self.session._speak(self._stream())
            await request
        except BaseException:
            request.cancel()
            raise
        return speech, self.reply, self.problem

    async def _stream(self):
        while (piece := await self.pieces.get()) is not None:
            yield piece

    def _put(self, text):
        if text:
            self.first_piece_at = self.first_piece_at or time.monotonic()
            self.said.append(text)
            self.pieces.put_nowait(text)

    def _read(self, loop):
        """Runs in a thread: the HTTP client is blocking."""
        session = self.session
        for line in session.client.turn_stream(session.route["callId"], session.route["sessionToken"], self.phrase.text,
                                               self.turn_id, session.config.turn_timeout_s):
            if line["type"] == "say":
                loop.call_soon_threadsafe(self._put, line["text"])
            elif line["type"] == "error":
                raise GatewayError(line.get("status", 500), line.get("body") or {})
            else:
                return line["reply"]
        raise ConnectionError("stream ended without a reply")

    async def _request(self):
        loop = asyncio.get_running_loop()
        try:
            for attempt in range(4):
                try:
                    self.reply = await asyncio.to_thread(self._read, loop)
                    await asyncio.sleep(0)  # let the last pieces arrive before the remainder is counted
                    said, text = " ".join(self.said), self.reply.get("text", "")
                    self._put(text[len(said):].strip() if text.startswith(said) else text)
                    return
                except GatewayError as exc:
                    reason = str(exc.body.get("reason", ""))
                    if exc.status == 409 and reason == "revision":
                        pass  # the first attempt is still being saved: ask again and get its answer
                    elif exc.status == 403 or reason == "call_finished":
                        self.problem = "call_finished"
                        return
                    elif exc.status == 409:
                        # Somebody took the dialogue over in the cabinet: the caller needs that person, not a hang-up.
                        self.problem = "operator"
                        return
                    elif exc.status == 429:
                        self.problem = "limit"
                        return
                    elif exc.status == 503 and reason or exc.status == 400:
                        self.problem = "ai_unavailable"
                        return
                except Exception as exc:
                    log.warning("turn attempt failed error=%s", type(exc).__name__)
                await asyncio.sleep(0.3 * (attempt + 1))
            self.problem = "backend_unavailable"
        finally:
            self.pieces.put_nowait(None)

    def record(self, speech, reply):
        def between(a, b):
            return max(0, int((b - a) * 1000)) if a and b else None

        phrase = self.phrase
        timing = {
            "sttMs": phrase.stt_ms,
            "llmMs": between(self.sent_at, self.first_piece_at),
            "ttsFirstAudioMs": between(self.first_piece_at, speech.first_audio_at),
            "responseMs": between(phrase.ended_at, speech.first_audio_at),
            "bargeInStopMs": speech.stop_ms,
        }
        return {
            "type": "turn", "turnId": self.turn_id,
            "caller": {"startMs": phrase.start_ms, "endMs": phrase.end_ms},
            "ai": {"startMs": speech.start_ms, "endMs": speech.end_ms, "interrupted": speech.interrupted, "spokenText": speech.heard()},
            "timing": {k: v for k, v in timing.items() if v is not None},
        }
