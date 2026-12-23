"""End-to-end checks with REAL SIP calls on the local stand: scripts/voice-local.sh smoke [scenario ...]

pjsua is the caller and the staff phone. Audio really crosses SIP/RTP, livekit-sip, LiveKit and the worker.
Speech is in the labelled test mode: a tone stands for a phrase (voice_gateway/test_phrases.json), so these
checks say nothing about recognition quality, voices, or the delays of paid providers."""

import asyncio
import json
import os
import pty
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

import numpy as np

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django  # noqa: E402

django.setup()

from django.core.cache import cache  # noqa: E402
from django.db import connection  # noqa: E402

from core import models as m  # noqa: E402
from voice_gateway import audio  # noqa: E402
from voice_gateway.speech import PHRASES, VOICE_HZ, phrase_frequency  # noqa: E402

STAND = Path(os.environ["VOICE_LOCAL_DIR"])
SEED = json.loads((STAND / "seed.json").read_text())
A, B = SEED["a"], SEED["b"]
SIP, IP = os.environ["VOICE_LOCAL_SIP"], os.environ["VOICE_LOCAL_IP"]
API = os.environ["VOICE_DJANGO_URL"]
STAFF_PORT = int(os.environ["VOICE_STAFF_PORT"])
SCRIPT = "scripts/voice-local.sh"
HELLO, PRICE, UNKNOWN_PRICE, BOOK, HUMAN, HOURS, BYE = range(7)
STAFF_HZ = 1900
ports = iter(range(15100, 15900, 4))


def check(condition, message):
    if not condition:
        raise AssertionError(message)


def timeline(items, total_s):
    """Caller audio: (second, phrase index) pairs on silence."""
    pcm = np.zeros(int(total_s * audio.RATE), dtype=np.int16)
    for at, index in items:
        part = audio.samples(audio.tone(phrase_frequency(index), 700))
        start = int(at * audio.RATE)
        pcm[start:start + len(part)] = part
    return pcm.tobytes()


class Phone:
    """One pjsua process. Everything it hears is written to a WAV file."""

    dialing = asyncio.Lock()

    def __init__(self, number, duration, pcm=None, port=None, answer=None):
        self.dir = Path(tempfile.mkdtemp(prefix="smoke-"))
        self.heard, self.output = self.dir / "heard.wav", bytearray()
        port = port or next(ports)
        self.args = [
            "pjsua", "--null-audio", "--no-tcp", f"--local-port={port}", f"--bound-addr={IP}", f"--ip-addr={IP}", f"--rtp-port={port + 20000}",
            f"--id=sip:{number}@{IP}", "--realm=*", "--username=pbx", f"--password={os.environ['VOICE_SIP_PASSWORD']}",
            f"--rec-file={self.heard}", "--auto-rec", f"--duration={duration}", "--log-level=4", "--app-log-level=4", "--max-calls=4",
        ]
        if pcm:
            audio.write_wav(self.dir / "say.wav", pcm)
            self.args += [f"--play-file={self.dir / 'say.wav'}", "--auto-play"]
        if answer:
            self.args.append(f"--auto-answer={answer}")

    async def start(self, target=None):
        if target:
            # livekit-sip built for macOS can crash in libsoxr when its first calls start in the same millisecond.
            async with Phone.dialing:
                await asyncio.sleep(0.5)
        master, slave = pty.openpty()  # to a file or a pipe pjsua writes its log with a long delay
        self.process = await asyncio.create_subprocess_exec(
            *self.args, *([f"sip:{target}@{SIP}"] if target else []), stdin=asyncio.subprocess.PIPE, stdout=slave, stderr=slave)
        os.close(slave)
        loop = asyncio.get_running_loop()

        def read():
            try:
                data = os.read(master, 65536)
            except OSError:
                data = b""
            if data:
                self.output += data
            else:
                loop.remove_reader(master)
                os.close(master)

        loop.add_reader(master, read)
        return self

    def text(self):
        return self.output.decode(errors="replace")

    async def until(self, pattern, timeout):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if found := re.search(pattern, self.text()):
                return found
            await asyncio.sleep(0.1)
        raise AssertionError(f"SIP: нет «{pattern}» за {timeout} с")

    async def ended(self, timeout):
        found = await self.until(r"DISCONNECTED \[reason=(\d+)", timeout)
        await self.quit()
        return int(found.group(1))

    async def keys(self, text):
        self.process.stdin.write(text.encode())
        await self.process.stdin.drain()

    async def quit(self):
        if self.process.returncode is None:
            try:
                await self.keys("q\n")
                await asyncio.wait_for(self.process.wait(), 5)
            except (asyncio.TimeoutError, ConnectionError):
                self.process.kill()
                await self.process.wait()

    def spectrum(self):
        with wave.open(str(self.heard)) as f:
            return np.frombuffer(f.readframes(f.getnframes()), np.int16), f.getframerate()

    def hears(self, hz):
        """Milliseconds in which the given tone dominates what this phone received."""
        data, rate = self.spectrum()
        step, count = rate // 20, 0
        for start in range(0, len(data) - step, step):
            part = data[start:start + step].astype(float)
            if np.sqrt(np.mean(part ** 2)) > 300:
                bins = np.abs(np.fft.rfft(part * np.hanning(step), n=rate))
                count += abs(int(np.argmax(bins[200:])) + 200 - hz) < 40
        return count * 50


async def db(fn):
    def run():
        try:
            return fn()
        finally:
            connection.close()
    return await asyncio.to_thread(run)


async def eventually(fn, timeout, message):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if value := await db(fn):
            return value
        await asyncio.sleep(0.3)
    raise AssertionError(message)


def http(path, token=None, company=None, method="GET", body=None):
    request = urllib.request.Request(path if path.startswith("http") else API + path, method=method,
                                     data=json.dumps(body).encode() if body is not None else None)
    request.add_header("Content-Type", "application/json") if body is not None else None
    if token:
        request.add_header("Authorization", f"Bearer {token}")
        request.add_header("X-Company-ID", company)
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            data = response.read()
            return response.status, json.loads(data) if "json" in response.headers.get("Content-Type", "") else data
    except urllib.error.HTTPError as exc:
        return exc.code, None


def caller_number():
    return f"+99650{int(time.time() * 1000) % 10_000_000:07d}{next(ports) % 1}"[:13]


def newest(company, caller):
    return m.Call.objects.filter(company_id=company["companyId"], caller=caller).order_by("-created_at").first()


def finished(company, caller):
    call = newest(company, caller)
    return call if call and call.state in ("ended", "failed") else None


async def script(*args, **env):
    process = await asyncio.create_subprocess_exec("bash", SCRIPT, *args, env={**os.environ, **env}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out, _ = await process.communicate()
    check(process.returncode == 0, out.decode()[-300:])


# ---- scenarios -----------------------------------------------------------------------------------

async def full_call():
    """T03 T04 T05 T06 T07 T18 T19 T20: conversation, prices, one lead, transcript, audio, access."""
    number = caller_number()
    phone = await Phone(number, 40, timeline([(6, PRICE), (12.5, UNKNOWN_PRICE), (21, BOOK), (29, BYE)], 40)).start(A["e164"])
    await phone.until("CONFIRMED", 10)
    code = await phone.ended(45)
    check(code == 200, f"SIP {code}")
    check(phone.hears(VOICE_HZ) > 5000, f"голос AI слышен только {phone.hears(VOICE_HZ)} мс")
    call = await eventually(lambda: finished(A, number), 10, "звонок не завершён в CRM")
    texts = [t["text"] for t in call.turns]
    said = " | ".join(texts)
    for index in (PRICE, UNKNOWN_PRICE, BOOK):
        check(PHRASES[index] in texts, f"нет реплики «{PHRASES[index]}»: {said}")
    check("виртуальный помощник" in texts[0], f"приветствие: {texts[0]}")
    check(re.search(r"1\s?500 сом", said), f"нет цены из БЗ: {said}")
    answer = texts[texts.index(PHRASES[UNKNOWN_PRICE]) + 1]
    check(not re.search(r"\d", answer), f"цена не из БЗ: {answer}")
    leads = await db(lambda: list(m.Lead.objects.filter(source="call", source_id=call.pk).select_related("contact")))
    check(len(leads) == 1, f"заявок {len(leads)}")
    check(leads[0].contact.phone == number and str(leads[0].company_id) == A["companyId"], "контакт или компания заявки")
    check((call.outcome, call.state) == ("lead_created", "ended"), f"{call.outcome} {call.state}")
    starts = [t["startMs"] for t in call.turns]
    check(starts == sorted(starts), "порядок реплик")
    check(call.metrics.get("timing", {}).get("responseMs"), "нет измеренных задержек")
    await eventually(lambda: (newest(A, number).postprocess_status == "done"), 75, "резюме не готово")
    recording = await eventually(lambda: m.CallRecording.objects.filter(call=call, status="ready").first(), 20, "запись не загружена")
    path = f"/api/v1/read/getCallRecording/?id={call.pk}"
    status, view = await asyncio.to_thread(http, path, A["tokens"]["owner"], A["companyId"])
    check(status == 200 and view["url"], f"ссылка: {status} {view}")
    status, content = await asyncio.to_thread(http, view["url"])
    check(status == 200 and len(content) == recording.size_bytes, f"скачивание: {status}")
    left, right = await asyncio.to_thread(decode, content)
    check(abs(peak(left) - phrase_frequency(PRICE)) < 700 and audio.rms(left) > 100, "левый канал: нет звонящего")
    check(abs(peak(right) - VOICE_HZ) < 40, f"правый канал: {peak(right)} Гц")
    check((await asyncio.to_thread(http, view["url"].split("?")[0]))[0] in (401, 403), "объект доступен без подписи")
    tampered = re.sub(r"X-Amz-Date=\d{8}", "X-Amz-Date=20200101", view["url"])
    check((await asyncio.to_thread(http, tampered))[0] in (400, 401, 403), "принята чужая дата подписи")
    for title, token, company, expected in (
        ("чужая компания", B["tokens"]["owner"], B["companyId"], 404), ("бухгалтер", A["tokens"]["accountant"], A["companyId"], 403),
        ("сотрудник без назначения", A["tokens"]["staff"], A["companyId"], 404), ("без входа", None, None, 401)):
        status, _ = await asyncio.to_thread(http, path, token, company)
        check(status == expected, f"{title}: {status}, ожидался {expected}")
    status, card = await asyncio.to_thread(http, f"/api/v1/read/getLead/?id={leads[0].pk}", A["tokens"]["admin"], A["companyId"])
    check(status == 200 and card["call"]["id"] == str(call.pk), "заявка не связана со звонком")
    timing = call.metrics["timing"]["responseMs"]
    return f"реплик {len(texts)}, заявка №{leads[0].number}, резюме {newest_engine(await db(lambda: newest(A, number)))}, запись {recording.duration_ms} мс, ответ p50 {timing['p50']} мс (тестовые провайдеры)"


def newest_engine(call):
    return call.summary_engine


def decode(content):
    with tempfile.NamedTemporaryFile(suffix=".mp3") as f:
        f.write(content)
        f.flush()
        raw = subprocess.run(["ffmpeg", "-v", "error", "-i", f.name, "-f", "s16le", "-ar", str(audio.RATE), "-ac", "2", "-"],
                             capture_output=True, check=True).stdout
    data = np.frombuffer(raw, np.int16).reshape(-1, 2)
    return data[:, 0].tobytes(), data[:, 1].tobytes()


def peak(pcm):
    return audio.dominant_frequency(pcm)


async def national_number():
    """A caller whom the operator presents as 0XXXXXXXXX is saved with the country code."""
    short = caller_number()[4:]
    phone = await Phone(f"0{short}", 18, timeline([(6, BOOK)], 20)).start(A["e164"])
    await phone.ended(30)
    call = await eventually(lambda: finished(A, f"+996{short}"), 10, "номер не приведён к международному виду")
    lead = await db(lambda: m.Lead.objects.select_related("contact").filter(source="call", source_id=call.pk).first())
    check(lead and lead.contact.phone == f"+996{short}", "у заявки нет телефона")
    return f"0{short[:3]}… -> +996{short[:3]}…"


async def refusals():
    """T09 T10: each reason gives a SIP refusal without an answer, and a stored code."""
    results = []

    async def refused(target, expected, company=A):
        number = caller_number()
        phone = await Phone(number, 12).start(target)
        code = await phone.ended(12)
        check(code >= 400 and "CONFIRMED" not in phone.text(), f"{expected}: звонок принят, SIP {code}")
        call = await db(lambda: m.Call.objects.filter(caller=number).first())
        if expected == "unknown_route":
            check(call is None, "создан звонок для неизвестного номера")
        else:
            check(call and call.end_reason == expected and call.outcome == "missed", f"{expected}: {call and call.end_reason}")
        results.append(expected)

    async def setting(model, before, after, reason, **where):
        rows = model.objects.filter(**where)
        await db(lambda: (rows.update(**after), cache.clear()))
        try:
            await refused(B["e164"], reason, B)
        finally:
            await db(lambda: (model.objects.filter(**where).update(**before), cache.clear()))

    company = B["companyId"]
    await refused("+996555999999", "unknown_route")
    await setting(m.Company, {"ai_mode": "leads_only"}, {"ai_mode": "off"}, "ai_off", pk=company)
    await setting(m.Company, {"ai_mode": "leads_only"}, {"ai_mode": "all_human"}, "all_human", pk=company)
    await setting(m.Moderation, {"status": "approved"}, {"status": "queued"}, "moderation_pending", company_id=company)
    await setting(m.Subscription, {"paid": True}, {"paid": False}, "billing_inactive", company_id=company)
    await setting(m.PhoneNumber, {"lines": 5}, {"lines": 1}, "line_limit_number", company_id=company) if await _hold_line() else None
    return ", ".join(results)


async def _hold_line():
    """Keeps one line of company B busy while the limit is checked."""
    phone = await Phone(caller_number(), 14).start(B["e164"])
    await phone.until("CONFIRMED", 10)
    asyncio.get_running_loop().call_later(12, lambda: asyncio.ensure_future(phone.quit()))
    return True


async def transfer_answered():
    """T11: a person answers; both hear each other; the AI is silent."""
    number = caller_number()
    staff = await Phone(A["staff"], 60, audio.tone(STAFF_HZ, 20000), port=STAFF_PORT, answer="200").start()
    try:
        phone = await Phone(number, 20, timeline([(6, HUMAN)] + [(t, HELLO) for t in (13, 15, 17)], 22)).start(A["e164"])
        await phone.until("CONFIRMED", 10)
        await staff.until("CONFIRMED", 20)
        await phone.ended(30)
        call = await eventually(lambda: finished(A, number), 10, "звонок не завершён")
        attempt = await db(lambda: m.CallTransfer.objects.get(call=call))
        check(attempt.status == "answered" and call.transferred and call.outcome == "transferred", f"{attempt.status} {call.outcome}")
        await staff.quit()
        check(phone.hears(STAFF_HZ) > 2000, f"звонящий слышит сотрудника {phone.hears(STAFF_HZ)} мс")
        check(staff.hears(phrase_frequency(HELLO)) > 500, "сотрудник не слышит звонящего")
        check(staff.hears(VOICE_HZ) == 0, f"AI говорил при сотруднике {staff.hears(VOICE_HZ)} мс")
        return f"ожидание {attempt.wait_ms} мс, завершил {call.end_reason}"
    finally:
        await staff.quit()


async def transfer_missed():
    """T12: no answer and busy. The second leg is cancelled, a callback is saved, the AI goes on."""
    notes = []
    for answer, expected in (("180", "no_answer"), ("486", "busy")):
        number = caller_number()
        staff = await Phone(A["staff"], 60, port=STAFF_PORT, answer=answer).start()
        try:
            phone = await Phone(number, 32, timeline([(6, HUMAN), (25, PRICE)], 34)).start(A["e164"])
            await staff.until("state changed to (EARLY|INCOMING)|Incoming", 20)
            code = int((await staff.until(r"DISCONNECTED \[reason=(\d+)", 15)).group(1))
            await phone.ended(40)
        finally:
            await staff.quit()
        call = await eventually(lambda: finished(A, number), 10, "звонок не завершён")
        attempt = await db(lambda: m.CallTransfer.objects.select_related("lead").get(call=call))
        check(attempt.status == expected and attempt.lead and attempt.lead.priority == "urgent", f"{attempt.status}, заявка {attempt.lead}")
        said = " | ".join(t["text"] for t in call.turns)
        check(f"Заявка №{attempt.lead.number}" in said and "1 500" in said.replace("\xa0", " "), f"после отказа: {said}")
        notes.append(f"{expected}: второе плечо SIP {code}, {attempt.wait_ms} мс")
    return "; ".join(notes)


async def hangup_and_silence():
    """T13: a dropped caller frees the line; a silent caller gets two questions and a goodbye."""
    dropped, silent = caller_number(), caller_number()
    one = await Phone(dropped, 7, timeline([(5.5, PRICE)], 9)).start(A["e164"])
    two = await Phone(silent, 45).start(A["e164"])
    await one.until("CONFIRMED", 10)
    one.process.kill()  # no BYE at all: the media timeout has to notice it
    code = await two.ended(45)
    call = await eventually(lambda: finished(A, silent), 10, "молчание: звонок не завершён")
    prompts = [t["text"] for t in call.turns if t["speaker"] == "ai"]
    check(call.end_reason == "silence" and len(prompts) == 4 and code == 200, f"молчание: {call.end_reason}, реплик {len(prompts)}")
    lost = await eventually(lambda: finished(A, dropped), 40, "обрыв: линия не освобождена")
    check(lost.lease_expires_at is None and lost.session_token_hash == "", "обрыв: сессия не закрыта")
    return f"молчание {call.duration_s} с, обрыв без BYE: {lost.state}/{lost.end_reason} через {lost.duration_s} с"


async def barge_in():
    """T14: the caller speaks over the greeting; the AI stops and answers the new phrase."""
    number = caller_number()
    phone = await Phone(number, 14, timeline([(1.6, PRICE)], 16)).start(A["e164"])
    await phone.ended(25)
    call = await eventually(lambda: finished(A, number), 10, "звонок не завершён")
    greeting = call.turns[0]
    check(greeting["interrupted"] and "записывается" not in greeting["text"], f"приветствие не прервано: {greeting}")
    check(any("1 500" in t["text"].replace("\xa0", " ") for t in call.turns), "нет ответа на фразу")
    data, rate = phone.spectrum()
    return f"сохранено услышанное: «{greeting['text']}»"


async def dtmf():
    """Keypad: 0 asks for a person."""
    number = caller_number()
    phone = await Phone(number, 18).start(B["e164"])
    await phone.until("CONFIRMED", 10)
    await asyncio.sleep(6)
    await phone.keys("#\n0\n")
    await phone.ended(25)
    call = await eventually(lambda: finished(B, number), 10, "звонок не завершён")
    check(any(a["name"] == "transfer_to_human" for a in call.tool_calls), f"функции: {call.tool_calls}")
    lead = await db(lambda: m.Lead.objects.filter(source="call", source_id=call.pk).first())
    check(lead and lead.priority == "urgent", "нет заявки на перезвон (сотрудник у компании не задан)")
    return f"0 -> заявка на перезвон №{lead.number}"


async def outage():
    """T15: Django is down when the call ends. Events wait in the outbox and arrive in order, once."""
    number = caller_number()
    phone = await Phone(number, 16, timeline([(6, PRICE)], 18)).start(A["e164"])
    await phone.until("CONFIRMED", 10)
    await asyncio.sleep(10)
    await script("stop-one", "api")
    await phone.ended(25)
    before = await db(lambda: newest(A, number))
    check(before.state == "active", f"состояние при недоступном Django: {before.state}")
    await script("stop-one", "voice")  # the worker restarts too: the queue is on disk
    await script("start-one", "api")
    await script("start-one", "voice")
    call = await eventually(lambda: finished(A, number), 40, "события не доставлены после восстановления")
    events = await db(lambda: list(m.CallEvent.objects.filter(call=call).order_by("created_at").values_list("sequence", "kind", "result")))
    check([e[0] for e in events] == sorted({e[0] for e in events}) and all(e[2] == "applied" for e in events), f"события: {events}")
    check(call.state == "ended" and any(t["speaker"] == "caller" for t in call.turns), f"{call.state}, реплик {len(call.turns)}")
    await eventually(lambda: m.CallRecording.objects.filter(call=call, status="ready").exists(), 40, "запись не догрузилась")
    return " -> ".join(e[1] for e in events)


async def worker_crash():
    """T15: the worker is killed in the middle of a call and picks the same call up again."""
    number = caller_number()
    phone = await Phone(number, 45, timeline([(6, PRICE)] + [(t, PRICE) for t in (24, 30, 36)], 47)).start(A["e164"])
    await phone.until("CONFIRMED", 10)
    await asyncio.sleep(11)
    await script("crash-one", "voice")
    await script("start-one", "voice")
    await phone.ended(60)
    calls = await db(lambda: m.Call.objects.filter(caller=number).count())
    call = await eventually(lambda: finished(A, number), 15, "звонок не завершён")
    asked = sum(t["text"] == PHRASES[PRICE] for t in call.turns)
    check(calls == 1, f"строк звонка {calls}")
    check(any("связь прервалась" in t["text"] for t in call.turns) and asked >= 2, f"продолжение: {[t['text'] for t in call.turns]}")
    starts = [t["startMs"] for t in call.turns]
    check(call.turns[0]["text"].startswith("Здравствуйте") and starts == sorted(starts), "шкала времени сбилась")
    recording = await eventually(lambda: m.CallRecording.objects.filter(call=call, status="ready").first(), 30, "запись не загружена")
    check(recording.duration_ms > starts[-1], f"запись {recording.duration_ms} мс короче разговора {starts[-1]} мс")
    return f"один звонок, запись {recording.duration_ms} мс, {len(call.turns)} реплик, итог {call.state}/{call.end_reason}"


async def providers_down():
    """T16: a dead provider with a backup is invisible to the caller; without one the call ends honestly."""
    dead = {"ELEVENLABS_URL": "http://127.0.0.1:9", "ELEVENLABS_API_KEY": "dead", "ELEVENLABS_VOICE_ID": "dead"}
    notes = []

    async def one_call(company, items, seconds):
        number = caller_number()
        phone = await Phone(number, seconds, timeline(items, seconds + 2)).start(company["e164"])
        await phone.until("CONFIRMED", 15)
        await phone.ended(seconds + 15)
        return phone, await eventually(lambda: finished(company, number), 15, "звонок не завершён")

    try:
        await script("stop-one", "voice")
        await script("start-one", "voice", VOICE_STT_PROVIDER="elevenlabs", VOICE_STT_FALLBACK="test",
                     VOICE_TTS_PROVIDER="elevenlabs", VOICE_TTS_FALLBACK="test", **dead)
        await asyncio.sleep(4)
        _, call = await one_call(A, [(7, PRICE)], 15)
        check(any("1 500" in t["text"].replace("\xa0", " ") for t in call.turns), "резервный провайдер не ответил")
        notes.append("STT и TTS: резерв ответил")

        await script("stop-one", "voice")
        await script("start-one", "voice", VOICE_TTS_PROVIDER="elevenlabs", **dead)
        await asyncio.sleep(4)
        phone, call = await one_call(B, [], 15)
        lead = await db(lambda: m.Lead.objects.filter(source="call", source_id=call.pk).first())
        check((call.state, call.end_reason) == ("failed", "tts_unavailable") and lead, f"{call.state}/{call.end_reason}, заявка {lead}")
        notes.append(f"TTS без резерва: сбой, перезвон №{lead.number}")

        await script("stop-one", "voice")
        await script("stop-one", "api")
        await script("start-one", "api", AI_PRIMARY_PROVIDER="anthropic", AI_OFFLINE_TEST_MODE="0", ANTHROPIC_API_KEY="")
        await script("start-one", "voice")
        await asyncio.sleep(5)
        _, call = await one_call(B, [(7, PRICE)], 25)
        lead = await db(lambda: m.Lead.objects.filter(source="call", source_id=call.pk).first())
        said = call.turns[-1]["text"]
        check(call.end_reason == "ai_unavailable" and lead and str(lead.number) in said, f"{call.end_reason}: {said}")
        notes.append(f"LLM: «{said}»")
    finally:
        await script("stop-one", "voice")
        await script("stop-one", "api")
        await script("start-one", "api")
        await script("start-one", "voice")
        await asyncio.sleep(4)
    return "; ".join(notes)


async def parallel(count=6):
    """T17 and the load smoke: calls to two companies at the same time do not mix."""
    started, before = time.monotonic(), _cpu()
    jobs = []
    for i in range(count):
        company = (A, B)[i % 2]
        number = caller_number()
        await asyncio.sleep(0.15)
        jobs.append((company, number, await Phone(number, 24, timeline([(7, PRICE), (15, BOOK)], 26)).start(company["e164"])))
    codes = await asyncio.gather(*(p.ended(40) for _, _, p in jobs))
    check(all(c == 200 for c in codes), f"SIP {codes}")
    delays = []
    for company, number, phone in jobs:
        call = await eventually(lambda: finished(company, number), 20, "звонок не завершён")
        said = " | ".join(t["text"] for t in call.turns).replace("\xa0", " ")
        if company is A:
            check("1 500 сом" in said and "Клиника" not in said, f"A: {said}")
        else:
            check("1 500" not in said and "Автосервис" not in said, f"B: {said}")
        leads = await db(lambda: list(m.Lead.objects.filter(source="call", source_id=call.pk).values_list("company_id", flat=True)))
        check([str(x) for x in leads] == [company["companyId"]], f"заявки {leads}")
        delays += [t["latencyMs"] for t in call.turns if "latencyMs" in t]
    delays.sort()
    return (f"{count} звонков, {len(delays)} ответов: p50 {delays[len(delays) // 2]} мс, max {delays[-1]} мс (тестовые провайдеры); "
            f"{time.monotonic() - started:.0f} с, CPU воркера {_cpu() - before:.1f} с")


def _cpu():
    pid = (STAND / "pid/voice").read_text().strip()
    out = subprocess.run(["ps", "-o", "time=", "-p", pid], capture_output=True, text=True).stdout.strip()
    parts = [float(x) for x in out.replace("-", ":").split(":")] if out else [0]
    return sum(x * 60 ** i for i, x in enumerate(reversed(parts)))


# Scenarios of one group run at the same time; groups run one after another.
GROUPS = [
    {"full_call": full_call, "barge_in": barge_in, "hangup_and_silence": hangup_and_silence, "dtmf": dtmf,
     "national_number": national_number},
    {"transfer_answered": transfer_answered, "refusals": refusals},
    {"transfer_missed": transfer_missed},
    {"parallel": parallel},
    {"outage": outage},
    {"worker_crash": worker_crash},
    {"providers_down": providers_down},
]


async def main(names):
    failed = 0
    for group in GROUPS:
        chosen = {k: v for k, v in group.items() if not names or k in names}
        results = await asyncio.gather(*(fn() for fn in chosen.values()), return_exceptions=True)
        for (name, fn), result in zip(chosen.items(), results):
            bad = isinstance(result, BaseException)
            failed += bad
            print(f"{'FAIL' if bad else 'PASS'}  {name}: {type(result).__name__ + ': ' if bad else ''}{result}", flush=True)
    return failed


if __name__ == "__main__":
    unknown = set(sys.argv[1:]) - {k for g in GROUPS for k in g}
    if unknown:
        raise SystemExit(f"Нет сценария: {', '.join(unknown)}. Есть: {', '.join(k for g in GROUPS for k in g)}")
    raise SystemExit(1 if asyncio.run(main(sys.argv[1:])) else 0)
