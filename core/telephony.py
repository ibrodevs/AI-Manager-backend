"""Telephony core: routing, admission, line limits, call lifecycle and signed events (TEL 07–14, TEL 20).

The voice gateway (SIP/PBX + media) is an external process. It talks to this module only through
signed HTTP requests. The gateway never chooses a company: the company comes from the dialed number
and the configured SIP trunk, checked here.
"""

import hashlib
import hmac
import logging
import re
import secrets
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as dt_timezone
from math import ceil

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework import status

from . import models as m
from .middleware import set_tenant
from .serializers import phone as normalize_phone
from .services import normalize_languages

log = logging.getLogger("core.telephony")

SCHEMA_VERSION = 2
FRESHNESS_S = 300
SESSION_TTL = timedelta(hours=2)
LEASE_TTL = timedelta(seconds=180)
ADMISSION_CACHE_S = 10  # TEL 08: a switch change applies to new calls within 10 seconds.
OPEN_STATES = ["received", "connecting", "active", "transferring"]
TERMINAL_STATES = ["ended", "failed"]
KB_COMPLETENESS_MIN = 70
TEST_TRUNK = "webrtc-test"  # browser test calls: no phone line, no billing
EVENT_KINDS = {
    "call.received": ([], None),
    "call.connecting": (["received"], "connecting"),
    "call.active": (["received", "connecting", "transferring"], "active"),
    "call.transferring": (["active"], "transferring"),
    "call.ended": (OPEN_STATES, "ended"),
    "call.failed": (OPEN_STATES, "failed"),
}
AI_DISCLOSURE = re.compile(r"\bAI\b|\bИИ\b|виртуальн|искусствен|жасалма|робот|бот\b", re.IGNORECASE)
RECORDING_NOTICE = re.compile(r"запис|жазыл|жазып", re.IGNORECASE)


class VoiceError(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "voice_error"


class VoiceConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_code = "conflict"


class VoiceUnavailable(APIException):
    status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    default_code = "voice_unavailable"


def sha256(value):
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


# ---- service authentication (TEL 10) --------------------------------------

def verify_service_request(request, method, path, raw_body):
    """Checks key id, freshness and HMAC over: timestamp, method, path and the exact body bytes.
    Errors are deliberately generic: they never say which part was wrong."""
    key_id = request.headers.get("X-Service-Key-Id", "")
    timestamp = request.headers.get("X-Service-Timestamp", "")
    signature = request.headers.get("X-Service-Signature", "")
    secret = settings.VOICE_SERVICE_KEYS.get(key_id) if key_id else None
    if not secret:
        raise PermissionDenied("Доступ запрещён.")
    cred = m.ServiceCredential.objects.filter(key_id=key_id, revoked_at=None).first()
    if not cred:
        raise PermissionDenied("Доступ запрещён.")
    try:
        if abs(time.time() - int(timestamp)) > FRESHNESS_S:
            raise ValueError()
    except ValueError:
        raise PermissionDenied("Истёкший или неверный запрос.")
    message = f"{timestamp}.{method}.{path}.".encode() + raw_body
    expected = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected):
        log.warning("voice signature rejected key_id=%s path=%s", key_id, path)
        raise PermissionDenied("Доступ запрещён.")
    m.ServiceCredential.objects.filter(pk=cred.pk).update(last_used_at=timezone.now())
    return key_id


def sign_service_request(secret, timestamp, method, path, raw_body):
    """Used by the gateway client and by tests. Same canonical string as verification."""
    message = f"{timestamp}.{method}.{path}.".encode() + raw_body
    return hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()


# ---- transactions with narrow visibility ----------------------------------

def _set_guc(name, value):
    if connection.vendor == "postgresql":
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config(%s, %s, true)", [name, value])


@contextmanager
def _company_tx(company_id):
    """Short transaction with the company's tenant context set inside it (RLS)."""
    try:
        uuid.UUID(str(company_id))
    except ValueError:
        raise PermissionDenied("Доступ запрещён.")
    with transaction.atomic():
        set_tenant(company_id)
        yield


# ---- admission (TEL 08) ----------------------------------------------------

def admission_reasons(company):
    """Shared with the cabinet: the same checks decide whether AI may answer a call."""
    now = timezone.now()
    reasons = []
    if company.status != "active":
        reasons.append("company_inactive")
    if company.ai_mode == "off":
        reasons.append("ai_off")
    elif company.ai_mode == "all_human":
        # The owner asked for people only: the AI must not pick up the phone.
        reasons.append("all_human")
    moderation = m.Moderation.objects.filter(company=company).order_by("-created_at").first()
    if not moderation or moderation.status != "approved":
        reasons.append("moderation_pending")
    subscription = m.Subscription.objects.filter(company=company).order_by("-period_end").first()
    if not subscription or not subscription.paid or subscription.period_end <= now:
        reasons.append("billing_inactive")
    elif subscription.minutes_total and subscription.overage_policy == "stop_ai":
        used = m.Call.objects.filter(
            company=company, started_at__gte=subscription.period_start, started_at__lt=subscription.period_end
        ).aggregate(n=Sum("billed_seconds"))["n"] or 0
        if used >= subscription.minutes_total * 60:
            reasons.append("minutes_exhausted")
    published = m.Questionnaire.objects.filter(company=company, status="published").first()
    if not published or published.completeness < KB_COMPLETENESS_MIN:
        reasons.append("kb_incomplete")
    return reasons, published, subscription


def voice_greeting(company, published):
    """The configured greeting, always with AI disclosure and, when calls are recorded, a notice (TZ 5, 21)."""
    greeting = str((published.fields or {}).get("style.greeting", "") or "").strip()
    if not greeting:
        saved = m.Assistant.objects.filter(company=company).values_list("settings", flat=True).first() or {}
        greeting = str(saved.get("greeting") or "").strip() or f"Здравствуйте, {company.name}."
    greeting = greeting[:400]
    if not AI_DISCLOSURE.search(greeting):
        greeting += " Я виртуальный помощник."
    if settings.AUDIO_STORAGE_ENABLED and not RECORDING_NOTICE.search(greeting):
        greeting += " Разговор записывается."
    return greeting


def cached_admission(company):
    key = f"voice-admission:{company.pk}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    reasons, published, subscription = admission_reasons(company)
    result = {
        "reasons": reasons,
        "kbVersion": published.version if published else None,
        "linesTotal": subscription.lines_total if subscription else 0,
        "greeting": voice_greeting(company, published) if published else "",
        "languages": normalize_languages((published.fields or {}).get("style.languages")) if published else [],
    }
    cache.set(key, result, ADMISSION_CACHE_S)
    return result


# ---- routing (TEL 07) and lines (TEL 09) -----------------------------------

def _resolve_number(e164, trunk_id):
    """Only the routed number is visible in this transaction (narrow RLS policy)."""
    with transaction.atomic():
        _set_guc("app.voice_route_e164", e164)
        return m.PhoneNumber.objects.filter(e164=e164).first()


def _open_calls(company, number=None):
    qs = m.Call.objects.filter(
        company=company, state__in=OPEN_STATES, lease_expires_at__gt=timezone.now()
    ).exclude(trunk_id=TEST_TRUNK)
    if number is not None:
        qs = qs.filter(number=number)
    return qs.count()


def route_call(data):
    """POST /voice/route/. Returns an allowed or refused decision; never reads knowledge content."""
    dialed = normalize_phone(str(data.get("dialed", "")))
    trunk_id = str(data.get("trunkId", ""))[:80]
    external_id = str(data.get("externalCallId", ""))[:200]
    caller_raw = str(data.get("caller", "") or "")
    caller = normalize_phone(caller_raw) if caller_raw else ""  # hidden Caller ID is allowed (T06)
    if not trunk_id or not external_id:
        raise ValidationError("Нужны trunkId и externalCallId.")

    number = _resolve_number(dialed, trunk_id)
    if not number or not number.trunk_id or number.trunk_id != trunk_id:
        # Unknown number or wrong trunk: no company, no knowledge, no call row (T03).
        log.info("voice route refused: unknown number or trunk")
        return {"allowed": False, "reason": "unknown_route"}

    token = secrets.token_urlsafe(32)
    now = timezone.now()
    with _company_tx(number.company_id):
        locked = m.Company.objects.select_for_update().filter(pk=number.company_id).first()
        if not locked:
            return {"allowed": False, "reason": "unknown_route"}
        admission = cached_admission(locked)
        existing = m.Call.objects.filter(company=locked, external_id=external_id).first()
        if existing:
            if existing.number_id != number.pk or existing.trunk_id != trunk_id:
                return {"allowed": False, "reason": "unknown_route"}
            if existing.state in TERMINAL_STATES:
                return {"allowed": False, "reason": "call_finished", "callId": str(existing.pk)}
            # Gateway retry of the same call: rotate the token, keep the one call row.
            existing.session_token_hash = sha256(token)
            existing.session_expires_at = now + SESSION_TTL
            existing.lease_expires_at = now + LEASE_TTL
            existing.save(update_fields=["session_token_hash", "session_expires_at", "lease_expires_at"])
            return _route_answer(locked, existing, token, admission, resumed=True)

        reasons = list(admission["reasons"])
        if not reasons:
            subscription_lines = admission["linesTotal"] or 0
            if _open_calls(locked, number) >= max(number.lines, 1):
                reasons.append("line_limit_number")
            elif _open_calls(locked) >= subscription_lines:
                reasons.append("line_limit_company")
        call = m.Call.objects.create(
            company=locked,
            number=number,
            caller=caller,
            contact=m.Contact.objects.filter(company=locked, phone=caller).first() if caller else None,
            kb_version=admission["kbVersion"],
            outcome="missed" if reasons else "no_result",
            external_id=external_id,
            trunk_id=trunk_id,
            started_at=now,
            state="failed" if reasons else "received",
            end_reason=reasons[0] if reasons else "",
            ended_at=now if reasons else None,
            session_token_hash="" if reasons else sha256(token),
            session_expires_at=None if reasons else now + SESSION_TTL,
            lease_expires_at=None if reasons else now + LEASE_TTL,
        )
        if reasons:
            log.info("voice call refused reason=%s", reasons[0])
            return {"allowed": False, "reason": reasons[0], "callId": str(call.pk), "companyId": str(locked.pk)}
        return _route_answer(locked, call, token, admission)


def _route_answer(company, call, token, admission, resumed=False):
    return {
        "allowed": True,
        "reason": "",
        "companyId": str(company.pk),
        "numberId": str(call.number_id),
        "callId": str(call.pk),
        "sessionToken": token,
        "kbVersion": admission["kbVersion"],
        "greeting": admission["greeting"],
        "languages": admission["languages"],
        "recordingEnabled": settings.AUDIO_STORAGE_ENABLED,
        "maxCallSeconds": max_call_seconds(company),
        # A restarted worker continues the same call: numbering goes on from here.
        "resumed": resumed,
        "state": call.state,
        "lastSequence": call.last_sequence,
        "elapsedMs": max(0, int((timezone.now() - call.connected_at).total_seconds() * 1000)) if call.connected_at else 0,
    }


def max_call_seconds(company):
    saved = m.Assistant.objects.filter(company=company).values_list("settings", flat=True).first() or {}
    try:
        minutes = int(saved.get("maxCallMinutes") or 10)
    except (TypeError, ValueError):
        minutes = 10
    return max(1, min(60, minutes)) * 60


# ---- session authorization for turns (TEL 10) -------------------------------

def authorize_session(call_id, token):
    """The token finds the call through a narrow policy on its hash, then binds call and company."""
    if not token:
        raise PermissionDenied("Доступ запрещён.")
    with transaction.atomic():
        _set_guc("app.voice_session_hash", sha256(token))
        call = m.Call.objects.filter(pk=call_id).first()
    if not call or call.session_token_hash != sha256(token):
        raise PermissionDenied("Доступ запрещён.")
    if call.session_expires_at is None or call.session_expires_at <= timezone.now():
        raise PermissionDenied("Сессия звонка истекла.")
    if call.state in TERMINAL_STATES:
        raise VoiceConflict({"detail": "Звонок уже завершён.", "reason": "call_finished"})
    return call


def run_call_turn(call_id, token, data):
    """One complete turn. The streaming endpoint consumes the same generator piece by piece."""
    return drain(stream_call_turn(call_id, token, data))


def drain(generator):
    while True:
        try:
            next(generator)
        except StopIteration as done:
            return done.value


def stream_call_turn(call_id, token, data):
    """Yields speakable text pieces, returns the saved reply. Nothing is yielded before it is safe to say."""
    from .assistant import stream_voice_turn

    text = str(data.get("message", "")).strip()
    if not 1 <= len(text) <= 1000:
        raise ValidationError({"detail": "Сообщение должно содержать от 1 до 1000 символов."})
    turn_id = str(data.get("turnId") or "")
    if not 8 <= len(turn_id) <= 80:
        raise ValidationError({"detail": "Некорректный turnId."})
    call = authorize_session(call_id, token)
    with transaction.atomic():
        set_tenant(call.company_id)
        company = m.Company.objects.get(pk=call.company_id)
        conv = call_conversation(call)
    # The model runs outside any transaction; the orchestrator opens its own short ones (AI 05).
    reply = yield from stream_voice_turn(company, call.pk, conv.pk, text, turn_id)
    with transaction.atomic():
        set_tenant(call.company_id)
        renew_lease(call.pk)
    return reply


def call_conversation(call):
    """The one dialogue of a call; created on first use. Needs the tenant context and a transaction."""
    locked = m.Call.objects.select_for_update().get(pk=call.pk)
    if locked.conversation_id is None:
        locked.conversation = m.Conversation.objects.create(
            company_id=locked.company_id, channel="phone", contact_id=locked.contact_id,
            external_id=locked.external_id or str(locked.pk),
        )
        locked.save(update_fields=["conversation"])
    call.conversation = locked.conversation
    return locked.conversation


def renew_lease(call_pk):
    """Only an open call has a lease: a late reply must not revive a finished one."""
    return m.Call.objects.filter(pk=call_pk, state__in=OPEN_STATES).update(lease_expires_at=timezone.now() + LEASE_TTL)


def heartbeat(call_id, token):
    """Keeps a silent but live call on its line. Not an event: it carries no order and is never replayed."""
    call = authorize_session(call_id, token)
    with transaction.atomic():
        set_tenant(call.company_id)
        renewed = renew_lease(call.pk)
        conv = call.conversation
    return {"state": call.state, "renewed": bool(renewed), "operatorTookOver": bool(conv and conv.state == "operator")}


# ---- signed lifecycle events (TEL 11–14) ------------------------------------

def _parse_time(value):
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        raise ValidationError("Некорректное время события.")
    if parsed.tzinfo is None:
        raise ValidationError("Время события должно содержать часовой пояс.")
    return parsed.astimezone(dt_timezone.utc)


def _billed_seconds(duration_s):
    # TEL 14: round up to 15 seconds once, on the first terminal transition only.
    return 0 if duration_s <= 0 else ceil(duration_s / 15) * 15


def apply_event(data, raw_body):
    if data.get("schemaVersion") != SCHEMA_VERSION:
        raise ValidationError("Неподдерживаемая версия схемы события.")
    event_id = str(data.get("eventId", ""))
    kind = str(data.get("kind", ""))
    company_id = str(data.get("companyId", ""))
    sequence = data.get("sequence")
    if not 1 <= len(event_id) <= 120 or kind not in EVENT_KINDS:
        raise ValidationError("Некорректное событие.")
    if not isinstance(sequence, int) or sequence < 1:
        raise ValidationError("Некорректный sequence.")
    occurred = _parse_time(data.get("occurredAt"))
    payload = data.get("payload") or {}
    if not isinstance(payload, dict):
        raise ValidationError("payload должен быть объектом.")
    external_id = str(data.get("externalCallId", ""))[:200]
    body_hash = sha256(raw_body)

    with _company_tx(company_id):
        company = m.Company.objects.filter(pk=company_id).first()
        if not company:
            raise PermissionDenied("Доступ запрещён.")
        call = m.Call.objects.select_for_update().filter(company=company, external_id=external_id).first()
        if not call:
            # The gateway sends route first; an event for an unknown call is retried later.
            raise VoiceUnavailable({"detail": "Звонок ещё не зарегистрирован.", "reason": "unknown_call"})

        existing = m.CallEvent.objects.filter(company=company, event_id=event_id).first()
        if existing:
            if existing.body_sha256 == body_hash:
                return {"result": "duplicate", "state": call.state}
            log.warning("voice event id reused with another body event_id=%s", event_id[:40])
            raise VoiceConflict({"detail": "eventId уже использован с другим содержимым.", "reason": "event_id_reused"})

        allowed_from, target = EVENT_KINDS[kind]
        result = "applied"
        if sequence <= call.last_sequence:
            result = "stale"
        elif target is None or call.state not in allowed_from:
            result = "ignored_transition"

        m.CallEvent.objects.create(
            company=company,
            event_id=event_id,
            call=call,
            kind=kind,
            sequence=sequence,
            occurred_at=occurred,
            body_sha256=body_hash,
            payload={k: str(v)[:300] for k, v in payload.items()},
            result=result,
            trace_id=str(data.get("traceId", ""))[:80],
        )
        if result == "applied":
            call.last_sequence = sequence
            call.lease_expires_at = timezone.now() + LEASE_TTL
            if target == "active" and call.connected_at is None:
                call.connected_at = occurred
            if target in TERMINAL_STATES:
                _finish_call(call, target, occurred, str(payload.get("reason", ""))[:40], payload.get("outcome"))
            else:
                call.state = target
            call.save()
        elif result == "stale":
            # Stored for diagnostics; never moves a finished call back (TEL 13).
            pass
        return {"result": result, "state": call.state}


def _close_call(call, target, ended_at, reason):
    """Terminal state, one billing calculation, and the end of the session and the lease."""
    call.state = target
    call.ended_at = ended_at
    call.end_reason = reason
    # Unanswered or cancelled before the answer: no billed seconds. Browser tests are never billed.
    call.duration_s = max(0, int((ended_at - call.connected_at).total_seconds())) if call.connected_at else 0
    call.billed_seconds = 0 if call.trunk_id == TEST_TRUNK else _billed_seconds(call.duration_s)
    call.session_token_hash = ""
    call.session_expires_at = None
    call.lease_expires_at = None


def _finish_call(call, target, occurred, reason, outcome):
    if call.state in TERMINAL_STATES:
        return
    _close_call(call, target, occurred, reason or ("provider" if target == "failed" else "normal"))
    if outcome in {"lead_created", "transferred", "no_result", "dropped", "missed"}:
        call.outcome = outcome
    # The dialogue, contact, lead and timings are taken from what Django saved, not from the event.
    from .voice_calls import finalize_call

    finalize_call(call)


# ---- lease sweeper (TEL 20) --------------------------------------------------

def expire_stale_calls(now=None):
    """Frees lines of calls whose gateway stopped renewing the lease. Runs from beat (TEL 20).

    The sweeper policy only finds expired calls. Each one is closed under its own tenant: a closed call no
    longer matches the sweeper policy, and PostgreSQL refuses an update that hides the row from its author."""
    from .voice_calls import finalize_call

    now = now or timezone.now()
    with transaction.atomic():
        _set_guc("app.voice_sweeper", "on")
        expired = list(m.Call.objects.filter(state__in=OPEN_STATES, lease_expires_at__lt=now).values_list("pk", "company_id"))
        _set_guc("app.voice_sweeper", "off")
    finished = 0
    for call_pk, company_id in expired:
        with _company_tx(company_id):
            # The gateway may have come back between the two transactions: the lease is checked again.
            call = m.Call.objects.select_for_update().filter(
                pk=call_pk, state__in=OPEN_STATES, lease_expires_at__lt=now).first()
            if call is None:
                continue
            _close_call(call, "failed", call.lease_expires_at, "gateway_lost")
            call.outcome = "dropped" if call.connected_at else "missed"
            finalize_call(call)
            call.save()
            finished += 1
    return finished


# ---- transfer to a staff member (TEL 15–18) ------------------------------------

def pick_transfer_target(company, number):
    """Target comes only from server settings: a staff member of this company with a transfer number,
    preferring the number's branch. The model never chooses it (TEL 15)."""
    from django.db.models import Q

    qs = m.Staff.objects.filter(company=company).exclude(transfer_phone="")
    if number is not None and number.branch_id:
        qs = qs.filter(Q(branch_id=number.branch_id) | Q(branch__isnull=True))
    return qs.order_by("created_at").first()


def request_transfer(conv, call):
    """Called by the orchestrator's transfer_to_human tool inside its own short transaction.
    The result sent to the model carries no phone number; the gateway gets the target separately."""
    if call is None or call.state in TERMINAL_STATES:
        return {"status": "call_not_open"}
    open_attempt = m.CallTransfer.objects.filter(call=call, status__in=["requested", "dialing"]).first()
    if open_attempt is None:
        staff = pick_transfer_target(conv.company, call.number)
        if staff is None:
            return {"status": "no_target"}
        open_attempt = m.CallTransfer.objects.create(
            company=conv.company, call=call, staff=staff, target_name=staff.name,
            target_e164=normalize_phone(staff.transfer_phone), status="requested",
        )
    return {
        "status": "transfer_requested",
        "transfer": {
            "transferId": str(open_attempt.pk),
            "targetE164": open_attempt.target_e164,
            "targetName": open_attempt.target_name,
            "timeoutS": settings.VOICE_TRANSFER_TIMEOUT_S,
        },
    }


TRANSFER_RESULTS = {"answered", "no_answer", "busy", "failed"}
PHRASES = {
    "ru": {
        "connecting": "Соединяю с сотрудником, оставайтесь на линии.",
        "busy": "Сейчас все заняты.",
        "cannot_continue": "Не могу продолжить разговор.",
        "lead": "Заявка №{number} создана, администратор свяжется с вами.",
        "ask_phone": "Назовите, пожалуйста, номер телефона, и администратор свяжется с вами.",
    },
    "ky": {
        "connecting": "Сизди кызматкер менен туташтырып жатам, линияда калыңыз.",
        "busy": "Азыр баары бош эмес.",
        "cannot_continue": "Сүйлөшүүнү уланта албайм.",
        "lead": "№{number} өтүнмө түзүлдү, администратор сиз менен байланышат.",
        "ask_phone": "Телефон номериңизди айтып коюңузчу, администратор сиз менен байланышат.",
    },
}
_KYRGYZ = re.compile(r"[ңөү]", re.IGNORECASE)


def phrase(language, key, **values):
    return PHRASES.get(language, PHRASES["ru"])[key].format(**values)


def text_language(text, languages):
    """Kyrgyz is recognised by its own letters; the same rule as in the voice worker."""
    if "ky" in languages and (_KYRGYZ.search(text or "") or languages == ["ky"]):
        return "ky"
    return "ru"


def call_language(call):
    """Language of service phrases: the caller's last words, within the company's languages."""
    last = m.Message.objects.filter(conversation_id=call.conversation_id, author="client").order_by("-created_at").first() if call.conversation_id else None
    return text_language(last.body if last else "", cached_admission(call.company)["languages"])


def record_transfer_result(call, transfer_id, result, wait_ms):
    """Saves the gateway's outcome. A callback lead is created and saved before the caller hears
    that it exists (TEL 18). Replays return the stored outcome."""
    if result not in TRANSFER_RESULTS:
        raise ValidationError("Некорректный результат перевода.")
    attempt = m.CallTransfer.objects.select_for_update().filter(call=call, pk=transfer_id).first()
    if attempt is None:
        raise VoiceError({"detail": "Перевод не найден.", "reason": "transfer_not_found"})
    if attempt.status not in ("requested", "dialing"):
        # The gateway may have lost the first answer: it gets the same facts again, nothing is created.
        number = attempt.lead.number if attempt.lead else None
        language = call_language(call)
        message = "" if attempt.status == "answered" else phrase(language, "busy") + " " + (
            phrase(language, "lead", number=number) if number else phrase(language, "ask_phone"))
        return {"status": attempt.status, "replayed": True, "message": message, "leadNumber": number,
                "needsPhone": attempt.status != "answered" and number is None}
    now = timezone.now()
    attempt.wait_ms = max(0, int(wait_ms or 0))
    attempt.ended_at = now
    if result == "answered":
        attempt.status = "answered"
        attempt.answered_at = now
        attempt.save()
        return {"status": "answered", "message": "", "leadNumber": None, "needsPhone": False}
    attempt.status = result
    saved = callback_lead(call, f"Перевод не удался: {result}")
    attempt.lead = saved["lead"]
    attempt.save()
    return {"status": result, "message": saved["message"], "leadNumber": saved["leadNumber"], "needsPhone": saved["needsPhone"]}


def callback_lead(call, comment, opening="busy"):
    """Saves an urgent callback for a known caller, or asks for a number. The text matches what was saved."""
    from .assistant import _create_lead_from_dialog

    language = call_language(call)
    if not call.caller:
        return {"lead": None, "leadNumber": None, "needsPhone": True,
                "message": f"{phrase(language, opening)} {phrase(language, 'ask_phone')}"}
    created, lead = _create_lead_from_dialog(
        {"company_id": call.company_id}, call_conversation(call), "callback", call.caller, "", "", comment, "", priority="urgent",
    )
    return {"lead": lead, "leadNumber": created["leadNumber"], "needsPhone": False,
            "message": f"{phrase(language, opening)} {phrase(language, 'lead', number=created['leadNumber'])}"}


# ---- reconciliation after a gateway restart (TEL 20) ---------------------------

def reconcile_open_calls(trunk_id):
    """Open calls of one trunk. The gateway compares them with its media service and resumes or closes each one."""
    trunk_id = str(trunk_id or "")[:80]
    if not trunk_id:
        raise ValidationError("Нужен trunkId.")
    rows = []
    with transaction.atomic():
        _set_guc("app.voice_reconcile_trunk", trunk_id)
        calls = m.Call.objects.select_related("number").filter(state__in=OPEN_STATES, trunk_id=trunk_id)
        for call in calls:
            if call.number is None:
                continue
            rows.append({
                "callId": str(call.pk),
                "companyId": str(call.company_id),
                "externalCallId": call.external_id or "",
                "state": call.state,
                "lastSequence": call.last_sequence,
                "dialed": call.number.e164,
                "caller": call.caller,
                "leaseExpiresAt": call.lease_expires_at.isoformat() if call.lease_expires_at else None,
            })
    return rows
