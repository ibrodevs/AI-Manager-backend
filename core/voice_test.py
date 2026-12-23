"""A test conversation from the browser with the same voice worker that answers the phone (no SIP, no billing).

Django creates the call and signs the LiveKit token. The worker trusts the call data because it is inside that
token: a browser cannot change it, and the call session is useless without the worker's own service key."""

import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid
from datetime import timedelta

from django.conf import settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from . import models as m
from .telephony import LEASE_TTL, OPEN_STATES, TEST_TRUNK, _route_answer, cached_admission, sha256

TEST_CALL_S = 300
TOKEN_TTL_S = 120  # time to join; a joined call is not cut when the token expires
ROUTE_ATTRIBUTE = "allmanager.route"


def configured():
    return bool(settings.LIVEKIT_PUBLIC_URL and settings.LIVEKIT_API_KEY and settings.LIVEKIT_API_SECRET)


def _jwt(claims):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value, separators=(",", ":")).encode()).rstrip(b"=")

    body = part({"alg": "HS256", "typ": "JWT"}) + b"." + part(claims)
    signature = hmac.new(settings.LIVEKIT_API_SECRET.encode(), body, hashlib.sha256).digest()
    return (body + b"." + base64.urlsafe_b64encode(signature).rstrip(b"=")).decode()


def start(company):
    from .voice_status import components

    if not configured():
        raise ValidationError({"detail": "Разговор через LiveKit не подключён: не задан публичный адрес или ключи.", "reason": "not_configured"})
    items = {x["key"]: x for x in components()[0]}
    for key in ("worker", "livekit", "stt", "tts", "llm"):  # the phone trunk is not needed here
        if items[key]["state"] not in {"ok", "test_mode"}:
            raise ValidationError({"detail": f"Голосовой воркер не готов. {items[key]['detail']}", "reason": items[key]["reason"]})
    admission = cached_admission(company)
    if not admission["kbVersion"]:
        raise ValidationError({"detail": "Сначала опубликуйте анкету.", "reason": "kb_incomplete"})
    now = timezone.now()
    # One test at a time: the previous one is closed and its worker stops at the next request.
    for old in m.Call.objects.select_for_update().filter(company=company, trunk_id=TEST_TRUNK, state__in=OPEN_STATES):
        old.state, old.end_reason, old.ended_at = "ended", "replaced", now
        old.session_token_hash, old.session_expires_at, old.lease_expires_at = "", None, None
        old.save()
    token, external = secrets.token_urlsafe(32), f"WEB_{uuid.uuid4().hex}"
    call = m.Call.objects.create(
        company=company, caller="", external_id=external, trunk_id=TEST_TRUNK, started_at=now, state="received",
        kb_version=admission["kbVersion"], flags=["web_test"], session_token_hash=sha256(token),
        session_expires_at=now + timedelta(seconds=TEST_CALL_S * 2), lease_expires_at=now + LEASE_TTL,
    )
    route = {**_route_answer(company, call, token, admission), "maxCallSeconds": TEST_CALL_S, "externalCallId": external}
    room, issued = f"call_web_{uuid.uuid4().hex}", int(time.time())
    jwt = _jwt({
        "iss": settings.LIVEKIT_API_KEY, "sub": f"web-{uuid.uuid4().hex[:12]}", "nbf": issued - 10, "exp": issued + TOKEN_TTL_S,
        "attributes": {ROUTE_ATTRIBUTE: json.dumps(route, ensure_ascii=False)},
        "video": {"room": room, "roomJoin": True, "canPublish": True, "canSubscribe": True, "canPublishData": False,
                  "canUpdateOwnMetadata": False, "canPublishSources": ["microphone"]},
    })
    return {"url": settings.LIVEKIT_PUBLIC_URL, "token": jwt, "callId": str(call.pk), "maxSeconds": TEST_CALL_S,
            "testMode": any(x["state"] == "test_mode" for x in items.values())}
