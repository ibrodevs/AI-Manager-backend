"""Uploads finished recordings. The files on disk are the queue: a restart or an outage loses nothing.

The worker has no storage keys. Django registers the file, signs one upload link, and then checks the object."""

import asyncio
import hashlib
import json
import logging
import time
from pathlib import Path

import aiohttp

from . import audio
from .client import GatewayError

log = logging.getLogger("voice.recordings")
FINAL_REASONS = {"storage_disabled"}
GIVE_UP_AFTER_S = 7 * 86400


class Uploader:
    def __init__(self, config, client, http, busy):
        self.directory = Path(config.recordings_dir)
        self.client, self.http = client, http
        self.busy = busy  # (external id, closed) -> the file is still being written or may be continued
        self.next_try = {}
        self.attempts = {}

    def pending(self):
        return sorted(self.directory.glob("*.json")) if self.directory.exists() else []

    async def run_once(self):
        done = 0
        for path in self.pending():
            if self.next_try.get(path.name, 0) > time.monotonic():
                continue
            try:
                meta = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if self.busy(meta["externalCallId"], meta.get("closed", False)):
                continue
            try:
                done += await self._upload(path, meta)
            except (GatewayError, aiohttp.ClientError, OSError, asyncio.TimeoutError) as exc:
                reason = exc.body.get("reason", "") if isinstance(exc, GatewayError) else str(exc)[:60] or type(exc).__name__
                if reason in FINAL_REASONS:
                    self._remove(path)  # recording was switched off: audio must not pile up on the worker
                    continue
                count = self.attempts[path.name] = self.attempts.get(path.name, 0) + 1
                self.next_try[path.name] = time.monotonic() + min(300, 2 ** min(count, 8))
                log.warning("recording upload postponed call=%s reason=%s attempt=%s", meta["externalCallId"], reason, count)
                if time.time() - path.stat().st_mtime > GIVE_UP_AFTER_S:
                    log.error("recording dropped after 7 days call=%s", meta["externalCallId"])
                    self._remove(path)
        return done

    async def _upload(self, path, meta):
        base = path.with_suffix("")
        encoded = await asyncio.to_thread(audio.encode_mp3, base)
        if encoded is None:
            self._remove(path)
            return 0
        target, duration = encoded
        content = await asyncio.to_thread(target.read_bytes)
        call = {"companyId": meta["companyId"], "externalCallId": meta["externalCallId"]}
        started = await asyncio.to_thread(self.client.post, "/api/v1/voice/recordings/", {
            **call, "format": "audio/mpeg", "sizeBytes": len(content), "durationMs": duration,
            "sha256": hashlib.sha256(content).hexdigest(),
        })
        if started.get("uploadUrl"):
            async with self.http.put(started["uploadUrl"], data=content, headers={"Content-Type": started["contentType"]},
                                     timeout=aiohttp.ClientTimeout(total=120)) as response:
                if response.status >= 300:
                    raise OSError(f"storage http {response.status}")
            await asyncio.to_thread(self.client.post, "/api/v1/voice/recordings/complete/", call)
        self._remove(path)
        log.info("recording stored call=%s ms=%s bytes=%s", meta["externalCallId"], duration, len(content))
        return 1

    def _remove(self, path):
        base = path.with_suffix("")
        for suffix in (".left.raw", ".right.raw", ".mp3", ".json"):
            base.with_suffix(suffix).unlink(missing_ok=True)
        self.next_try.pop(path.name, None)
        self.attempts.pop(path.name, None)
