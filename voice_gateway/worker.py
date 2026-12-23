"""The voice worker process: `python -m voice_gateway.worker`.

It finds new calls (LiveKit webhook, plus a scan that also covers lost webhooks and restarts), runs one
CallSession per call, resends durable messages, uploads recordings, and reports its health to Django."""

import asyncio
import contextlib
import logging
import os
import signal
import time

import aiohttp
from aiohttp import web
from livekit import api

from . import speech
from .client import GatewayClient
from .config import ConfigError, load, provider_problem
from .media import AGENT_KIND, AGENT_PREFIX, ROOM_PREFIX, LiveKitServer, inbound_leg, sip_health
from .outbox import Outbox, flush
from .recordings import Uploader
from .runtime import reconcile
from .session import CallSession

log = logging.getLogger("voice.worker")
SCAN_S = 2
STATUS_S = 15
PROVIDER_CHECK_S = 300


class LiveMedia:
    """Answer for `reconcile`: which calls still have their caller in a room."""

    def __init__(self, alive):
        self.alive = alive

    def participant_alive(self, external_call_id):
        return external_call_id in self.alive


class Worker:
    def __init__(self, config):
        self.config = config
        config.data_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(config.data_dir, 0o700)
        self.outbox = Outbox(str(config.outbox_path))
        self.client = GatewayClient(config.django_url, config.key_id, config.key_secret)
        self.sessions = {}  # room -> (session, task)
        self.finished_rooms = {}
        self.stopping = asyncio.Event()
        self.components = {name: {"state": "unavailable", "reason": "unavailable"} for name in ("livekit", "sip", "stt", "tts")}
        self.django_ok = False
        self.reconciled = False
        self.orphans = set()  # calls found alive after a restart and not taken yet
        self.provider_checked = 0.0
        self.counters = {"calls_total": 0, "calls_refused_total": 0, "calls_failed_total": 0}
        self.provider_errors = {}

    # ---- calls --------------------------------------------------------------------------

    def _provider_error(self, side, code):
        self.provider_errors[(side, code)] = self.provider_errors.get((side, code), 0) + 1
        self.provider_checked = 0.0  # look at the provider again soon

    def recording_busy(self, external_id, closed):
        """A file without its closing mark belongs to a call that was cut by a crash. If that caller is still
        connected, the next session continues the same file, so nothing is uploaded before that is known."""
        if external_id in {session.external_id for session, _ in self.sessions.values()}:
            return True
        return not closed and (not self.reconciled or external_id in self.orphans)

    async def take(self, room):
        """Starts a session for a room with a waiting caller, unless another worker is already in it."""
        if self.stopping.is_set() or room in self.sessions or room in self.finished_rooms:
            return
        self.sessions[room] = (CallSession(self.config, self.client, self.outbox, self.server, self.http, room, self._provider_error), None)
        try:
            people = await self.server.participants(room)
            mine = f"{AGENT_PREFIX}{self.config.instance_id}"
            foreign = any(p.kind == AGENT_KIND and p.identity != mine for p in people)
            if not inbound_leg(people) or foreign:
                self.sessions.pop(room)
                return
        except Exception:
            self.sessions.pop(room, None)
            raise
        if len(self.sessions) > self.config.max_calls:
            log.warning("call refused: worker limit %s", self.config.max_calls)
            self.sessions.pop(room)
            self.counters["calls_refused_total"] += 1
            await self.server.close_room(room)
            return
        session = self.sessions[room][0]
        self.counters["calls_total"] += 1
        self.sessions[room] = (session, asyncio.create_task(self._run(room, session)))

    async def _run(self, room, session):
        try:
            result = await session.run()
            if result and result["status"] == "refused":
                self.counters["calls_refused_total"] += 1
            elif result and result["status"] == "failed":
                self.counters["calls_failed_total"] += 1
        except Exception:
            log.exception("session crashed room=%s", room)
        finally:
            self.sessions.pop(room, None)
            self.orphans.discard(session.external_id)
            self.finished_rooms[room] = time.monotonic()  # LiveKit may list a closed room a little longer

    async def _scan(self):
        while not self.stopping.is_set():
            try:
                for room in await self.server.rooms():
                    await self.take(room)
                self._set("livekit", "ok")
                if self.orphans and not self.sessions:
                    self.orphans &= set(await self.server.live_calls())
                horizon = time.monotonic() - 60
                self.finished_rooms = {k: v for k, v in self.finished_rooms.items() if v > horizon}
            except Exception as exc:
                self._set("livekit", "unavailable", "unavailable")
                log.warning("room scan failed error=%s", type(exc).__name__)
            await self._pause(SCAN_S)

    async def _reconcile(self):
        """Once after a start: calls whose caller has gone are closed; live ones are taken again by the scan."""
        while not self.stopping.is_set() and not self.reconciled:
            try:
                alive = await self.server.live_calls()
                decisions = await asyncio.to_thread(reconcile, self.client, self.outbox, LiveMedia(set(alive)), self.config.trunk_id)
                self.orphans = set(alive)
                self.reconciled = True
                if decisions:
                    log.info("reconciled %s", decisions)
            except Exception as exc:
                log.warning("reconcile postponed error=%s", type(exc).__name__)
                await self._pause(3)

    # ---- background work --------------------------------------------------------------------

    async def _pause(self, seconds):
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self.stopping.wait(), seconds)

    async def _deliver(self):
        last_purge = 0.0
        while not self.stopping.is_set():
            try:
                await asyncio.to_thread(flush, self.outbox, self.client)
                await self.uploader.run_once()
                if time.monotonic() - last_purge > 3600:
                    await asyncio.to_thread(self.outbox.purge)
                    last_purge = time.monotonic()
            except Exception as exc:
                log.warning("delivery failed error=%s", type(exc).__name__)
            await self._pause(1)

    def _set(self, name, state, reason="", provider=""):
        self.components[name] = {"state": state, "reason": reason, "provider": provider}

    async def _check_speech(self):
        for side in ("stt", "tts"):
            name = self.config.stt if side == "stt" else self.config.tts
            if self.config.engine == "openai_realtime":
                name = "openai"
            problem = provider_problem(self.config, side)
            if problem:
                self._set(side, "not_configured", problem, name)
            elif name == "test":
                self._set(side, "test_mode", "test_mode", name)
            elif name == "elevenlabs":
                state = await speech.elevenlabs_check(self.http, self.config, side)
                self._set(side, "ok" if state == "ok" else "unavailable", "" if state == "ok" else state, name)
            else:
                from .realtime import openai_check

                state = await openai_check(self.http, self.config)
                self._set(side, "ok" if state == "ok" else "unavailable", "" if state == "ok" else state, name)

    async def _report(self):
        while not self.stopping.is_set():
            try:
                inbound, _ = await self.server.trunks()
                # Trunks live in LiveKit and stay there when the SIP process is dead, so it is asked directly.
                problem = await sip_health(self.http, self.config)
                if problem:
                    self._set("sip", "unavailable", problem)
                else:
                    self._set("sip", "ok" if inbound else "not_configured", "" if inbound else "no_trunk")
            except Exception:
                self._set("sip", "unavailable", "unavailable")
            if time.monotonic() - self.provider_checked > PROVIDER_CHECK_S or not self.provider_checked:
                self.provider_checked = time.monotonic()
                with contextlib.suppress(Exception):
                    await self._check_speech()
            try:
                await asyncio.to_thread(self.client.post, "/api/v1/voice/status/", {
                    "instanceId": self.config.instance_id, "components": self.components,
                    "activeCalls": len(self.sessions), "outboxPending": self.outbox.counts().get("pending", 0),
                })
                self.django_ok = True
            except Exception as exc:
                self.django_ok = False
                log.warning("status report failed error=%s", type(exc).__name__)
            await self._pause(STATUS_S)

    # ---- HTTP ------------------------------------------------------------------------------------

    async def _webhook(self, request):
        body = await request.text()
        try:
            event = self.webhooks.receive(body, request.headers.get("Authorization", ""))
        except Exception:
            return web.Response(status=401)
        if event.event in {"participant_joined", "room_started"} and event.room.name.startswith(f"{ROOM_PREFIX}_"):
            task = asyncio.create_task(self.take(event.room.name))
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        return web.Response()

    async def _health(self, request):
        return web.json_response({"status": "ok"})

    async def _ready(self, request):
        """Ready means: a call that arrives now will be answered. Test mode is ready, and says so."""
        checks = {"django": "ok" if self.django_ok else "unavailable", "reconciled": self.reconciled,
                  **{k: v["state"] for k, v in self.components.items()}}
        ready = self.django_ok and not self.stopping.is_set() and all(
            v["state"] in {"ok", "test_mode"} for v in self.components.values())
        return web.json_response({
            "status": "ready" if ready else "not_ready", "checks": checks, "testMode": self.config.test_mode,
            "activeCalls": len(self.sessions), "outbox": self.outbox.counts(),
        }, status=200 if ready else 503)

    async def _metrics(self, request):
        lines = [f"voice_active_calls {len(self.sessions)}"]
        lines += [f"voice_{name} {value}" for name, value in self.counters.items()]
        lines += [f'voice_outbox_messages{{status="{k}"}} {v}' for k, v in self.outbox.counts().items()]
        lines += [f'voice_provider_errors_total{{side="{s}",code="{c}"}} {v}' for (s, c), v in self.provider_errors.items()]
        lines.append(f"voice_recordings_pending {len(self.uploader.pending())}")
        return web.Response(text="\n".join(lines) + "\n")

    # ---- process ------------------------------------------------------------------------------------

    async def run(self):
        loop = asyncio.get_running_loop()
        for name in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(name, self.stopping.set)
        self.http = aiohttp.ClientSession()
        self.server = LiveKitServer(self.config)
        self.uploader = Uploader(self.config, self.client, self.http, self.recording_busy)
        self.webhooks = api.WebhookReceiver(api.TokenVerifier(self.config.livekit_key, self.config.livekit_secret))
        app = web.Application()
        app.add_routes([web.post("/livekit/webhook", self._webhook), web.get("/health", self._health),
                        web.get("/ready", self._ready), web.get("/metrics", self._metrics)])
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        await web.TCPSite(runner, self.config.http_host, self.config.http_port).start()
        if self.config.test_mode:
            log.warning("TEST MODE: speech is replaced with tones, real callers must not be served")
        log.info("worker started instance=%s engine=%s stt=%s tts=%s", self.config.instance_id, self.config.engine, self.config.stt, self.config.tts)
        jobs = [asyncio.create_task(job()) for job in (self._reconcile, self._scan, self._deliver, self._report)]
        await self.stopping.wait()
        await self._drain()
        await asyncio.gather(*jobs, return_exceptions=True)
        await runner.cleanup()
        await self.server.close()
        await self.http.close()
        self.outbox.close()
        log.info("worker stopped")

    async def _drain(self):
        """New calls are left to others; live ones get time to finish, then are closed honestly."""
        tasks = [task for _, task in self.sessions.values() if task]
        log.info("stopping: active calls %s", len(tasks))
        if tasks:
            await asyncio.wait(tasks, timeout=self.config.drain_s)
        for session, task in list(self.sessions.values()):
            if task and not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(asyncio.to_thread(flush, self.outbox, self.client), 10)


def main():
    logging.basicConfig(level=os.getenv("VOICE_LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("livekit").setLevel(logging.CRITICAL)  # native WebRTC diagnostics, not call problems
    try:
        config = load()
    except ConfigError as exc:
        raise SystemExit(f"Голосовой воркер не запущен. {exc}")
    asyncio.run(Worker(config).run())


if __name__ == "__main__":
    main()
