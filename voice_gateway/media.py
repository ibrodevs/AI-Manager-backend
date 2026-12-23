"""LiveKit side of a call: one room, the caller's SIP participant, the AI voice, and an optional staff leg.

Route: operator trunk -> Asterisk (PJSIP) -> livekit-sip -> LiveKit room -> this worker.
Numbers and the trunk are read from attributes that livekit-sip sets on the SIP participant. A caller cannot
write them, and the trunk accepts calls only from the PBX, so they are trusted."""

import asyncio
import json
import logging
import re
import time
import uuid

import aiohttp
from google.protobuf.duration_pb2 import Duration
from livekit import api, rtc

from . import audio

log = logging.getLogger("voice.media")

ROOM_PREFIX = "call"
AGENT_PREFIX = "ai-"
STAFF_PREFIX = "staff-"
WEB_PREFIX = "web-"  # a test call from the cabinet; its token and attributes are signed by Django
ROUTE_ATTRIBUTE = "allmanager.route"
TRUNK_ATTRIBUTE = "allmanager.trunk"  # set by the PBX header X-Trunk-Id, see provision.py
SIP_KIND = rtc.ParticipantKind.PARTICIPANT_KIND_SIP
AGENT_KIND = rtc.ParticipantKind.PARTICIPANT_KIND_AGENT
NO_ANSWER_CODES = {408, 480, 487}
BUSY_CODES = {486, 600, 603}


class MediaError(RuntimeError):
    pass


NATIONAL_DIGITS = {"996": 9, "7": 10}  # Kyrgyzstan; Kazakhstan and Russia


def e164(value, country="996"):
    """`sip:996555…`, `+996 555 …`, `0555…` and `555123456` become +996555…; a hidden number becomes empty.

    Operators often send domestic numbers without the country code. Losing one would leave a callback without a phone."""
    digits = re.sub(r"\D", "", re.sub(r"^sips?:|@.*$", "", value or "", flags=re.IGNORECASE))
    digits = digits[2:] if digits.startswith("00") else digits
    national = NATIONAL_DIGITS.get(country)
    if national:
        prefix = "8" if country == "7" else "0"
        if len(digits) == national + 1 and digits.startswith(prefix):
            digits = country + digits[1:]
        elif len(digits) == national and not (value or "").strip().startswith("+" + country):
            digits = country + digits
    return f"+{digits}" if 8 <= len(digits) <= 15 and not digits.startswith("0") else ""


def mask(number):
    return f"***{number[-3:]}" if number else "hidden"


def http_url(url):
    return re.sub(r"^ws", "http", url)


def inbound_leg(participants):
    """The caller: a SIP participant that this worker did not dial itself, or a browser test call."""
    return next((p for p in participants if (p.kind == SIP_KIND and not p.identity.startswith(STAFF_PREFIX))
                 or (p.identity.startswith(WEB_PREFIX) and p.attributes.get(ROUTE_ATTRIBUTE))), None)


def call_info(participant, default_trunk, country="996"):
    attributes = dict(participant.attributes)
    if attributes.get(ROUTE_ATTRIBUTE) and participant.kind != SIP_KIND:
        route = json.loads(attributes[ROUTE_ATTRIBUTE])
        return {"external_id": route["externalCallId"], "dialed": "web", "caller": "", "trunk_id": "", "route": route}
    return {
        "external_id": attributes.get("sip.callID", ""),
        "dialed": e164(attributes.get("sip.trunkPhoneNumber"), country),
        "caller": e164(attributes.get("sip.phoneNumber"), country),
        "trunk_id": attributes.get(TRUNK_ATTRIBUTE) or default_trunk,
    }


async def sip_health(http, config):
    """Health port of livekit-sip: an empty string, `overloaded` or `unavailable`.

    Above its CPU limit livekit-sip is alive but refuses new calls and says so here.
    Without VOICE_SIP_HEALTH_URL the process is not checked."""
    if not config.sip_health_url:
        return ""
    try:
        async with http.get(config.sip_health_url, timeout=aiohttp.ClientTimeout(total=3)) as response:
            return "" if response.status == 200 else "overloaded"
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return "unavailable"


class LiveKitServer:
    """Server API: rooms, participants and outgoing SIP legs."""

    def __init__(self, config):
        self.config = config
        self.api = api.LiveKitAPI(http_url(config.livekit_url), config.livekit_key, config.livekit_secret)
        self.outbound_trunk = None

    async def close(self):
        await self.api.aclose()

    async def rooms(self):
        reply = await self.api.room.list_rooms(api.ListRoomsRequest())
        return [room.name for room in reply.rooms if room.name.startswith(f"{ROOM_PREFIX}_")]

    async def participants(self, room):
        try:
            return list((await self.api.room.list_participants(api.ListParticipantsRequest(room=room))).participants)
        except api.TwirpError as exc:
            if exc.code == "not_found":
                return []
            raise

    async def live_calls(self):
        """External ids of calls whose caller is still connected, with their rooms."""
        found = {}
        for room in await self.rooms():
            caller = inbound_leg(await self.participants(room))
            if caller:
                found[call_info(caller, "")["external_id"]] = room
        return found

    async def close_room(self, room):
        """Ends every leg. Before the answer the caller gets 486 Busy; after it, a normal BYE."""
        try:
            await self.api.room.delete_room(api.DeleteRoomRequest(room=room))
        except api.TwirpError as exc:
            if exc.code != "not_found":
                log.warning("room close failed code=%s", exc.code)

    async def remove(self, room, identity):
        try:
            await self.api.room.remove_participant(api.RoomParticipantIdentity(room=room, identity=identity))
        except api.TwirpError as exc:
            if exc.code != "not_found":
                log.warning("participant remove failed code=%s", exc.code)

    async def trunks(self):
        inbound = (await self.api.sip.list_inbound_trunk(api.ListSIPInboundTrunkRequest())).items
        outbound = (await self.api.sip.list_outbound_trunk(api.ListSIPOutboundTrunkRequest())).items
        self.outbound_trunk = next((t.sip_trunk_id for t in outbound if t.name == self.config.outbound_trunk_name), None)
        return len(inbound), self.outbound_trunk

    async def dial(self, room, target_e164, timeout_s):
        """Calls a staff member into the room. Returns the real outcome of the SIP leg.

        LiveKit sends CANCEL when `ringing_timeout` ends, so an unanswered leg does not keep ringing."""
        started = time.monotonic()
        identity = f"{STAFF_PREFIX}{uuid.uuid4().hex[:8]}"

        def outcome(result, reason=""):
            return {"result": result, "waitMs": int((time.monotonic() - started) * 1000), "identity": identity, "reason": reason}

        if not self.outbound_trunk:
            await self.trunks()
        if not self.outbound_trunk:
            return outcome("failed", "no_outbound_trunk")
        request = api.CreateSIPParticipantRequest(
            sip_trunk_id=self.outbound_trunk, sip_call_to=target_e164, room_name=room,
            participant_identity=identity, participant_name="staff", wait_until_answered=True,
            play_dialtone=True, hide_phone_number=True, ringing_timeout=Duration(seconds=max(5, min(80, int(timeout_s)))),
        )
        try:
            await self.api.sip.create_sip_participant(request)
            return outcome("answered")
        except asyncio.CancelledError:
            await asyncio.shield(self.remove(room, identity))  # the caller hung up while the phone was ringing
            raise
        except api.TwirpError as exc:
            code = getattr(exc, "sip_status_code", None)
            await self.remove(room, identity)
            waited = time.monotonic() - started >= timeout_s - 1
            if code in BUSY_CODES:
                return outcome("busy", f"sip_{code}")
            if code in NO_ANSWER_CODES or (code is None and (waited or exc.code == "deadline_exceeded")):
                return outcome("no_answer", f"sip_{code}" if code else "timeout")
            log.warning("staff leg failed code=%s sip=%s", exc.code, code)
            return outcome("failed", f"sip_{code}" if code else exc.code)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            await self.remove(room, identity)
            return outcome("failed", "livekit_unreachable")


class CallMedia:
    """This worker's seat in the room of one call."""

    def __init__(self, config, room_name):
        self.config = config
        self.room_name = room_name
        self.room = rtc.Room()
        self.caller_identity = None
        self.source = None
        self.answered = asyncio.Event()
        self.caller_gone = asyncio.Event()
        self.staff_gone = asyncio.Event()
        self.disconnect_reason = ""
        self.staff_identity = None
        self.dtmf = asyncio.Queue()
        self.frames = asyncio.Queue()  # (channel, pcm): 0 caller, 1 staff
        self.streams = {}

    async def join(self):
        """Subscribes to audio. The caller still hears ringing: nothing is published yet."""
        self.room.on("track_subscribed", self._on_track)
        self.room.on("participant_disconnected", self._on_left)
        self.room.on("participant_attributes_changed", self._on_attributes)
        self.room.on("sip_dtmf_received", lambda event: self.dtmf.put_nowait(event.digit))
        self.room.on("disconnected", lambda *_: self._lost("media_lost"))
        token = (
            api.AccessToken(self.config.livekit_key, self.config.livekit_secret)
            .with_identity(f"{AGENT_PREFIX}{self.config.instance_id}")
            .with_kind("agent")
            .with_grants(api.VideoGrants(room_join=True, room=self.room_name, can_publish=True, can_subscribe=True))
            .to_jwt()
        )
        for last in (False, True):  # the caller is still hearing ringing: one short retry costs nothing
            try:
                await asyncio.wait_for(self.room.connect(self.config.livekit_url, token, rtc.RoomOptions(auto_subscribe=True)), 5)
                break
            except (rtc.ConnectError, asyncio.TimeoutError) as exc:
                if last:
                    raise MediaError("livekit_unreachable") from exc
                await asyncio.sleep(0.3)
        caller = inbound_leg(self.room.remote_participants.values())
        if not caller:
            raise MediaError("caller_left")
        self.caller_identity = caller.identity
        if caller.attributes.get("sip.callStatus") == "active" or caller.identity.startswith(WEB_PREFIX):
            self.answered.set()
        return caller

    async def answer(self, timeout_s=10):
        """Publishing the AI voice is what makes livekit-sip send 200 OK."""
        self.source = rtc.AudioSource(audio.RATE, 1, queue_size_ms=400)
        track = rtc.LocalAudioTrack.create_audio_track("ai-voice", self.source)
        await self.room.local_participant.publish_track(track, rtc.TrackPublishOptions(source=rtc.TrackSource.SOURCE_MICROPHONE))
        waiters = [asyncio.ensure_future(e.wait()) for e in (self.answered, self.caller_gone)]
        try:
            await asyncio.wait(waiters, timeout=timeout_s, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
        return self.answered.is_set() and not self.caller_gone.is_set()

    def _on_attributes(self, changed, participant):
        if participant.identity == self.caller_identity and changed.get("sip.callStatus") == "active":
            self.answered.set()

    def _on_track(self, track, publication, participant):
        if track.kind != rtc.TrackKind.KIND_AUDIO or participant.kind == AGENT_KIND:
            return
        channel = 1 if participant.identity.startswith(STAFF_PREFIX) else 0
        self.streams[participant.identity] = asyncio.create_task(self._pump(track, channel))

    async def _pump(self, track, channel):
        stream = rtc.AudioStream.from_track(track=track, sample_rate=audio.RATE, num_channels=1, frame_size_ms=audio.FRAME_MS)
        try:
            async for event in stream:
                self.frames.put_nowait((channel, bytes(event.frame.data)))
        finally:
            await stream.aclose()

    def _on_left(self, participant):
        if participant.identity == self.caller_identity:
            self.disconnect_reason = "client"
            self.caller_gone.set()
        elif participant.identity.startswith(STAFF_PREFIX):
            self.staff_gone.set()

    def _lost(self, reason):
        self.disconnect_reason = self.disconnect_reason or reason
        self.caller_gone.set()

    async def play(self, pcm):
        """Waits while the short queue is full, so an interruption leaves little to throw away."""
        await self.source.capture_frame(rtc.AudioFrame(pcm, audio.RATE, 1, len(pcm) // 2))

    def queued_ms(self):
        return int(self.source.queued_duration * 1000)

    def stop_playing(self):
        self.source.clear_queue()

    async def played(self):
        await self.source.wait_for_playout()

    async def leave(self):
        for task in self.streams.values():
            task.cancel()
        await asyncio.gather(*self.streams.values(), return_exceptions=True)
        await self.room.disconnect()
        if self.source:
            await self.source.aclose()
