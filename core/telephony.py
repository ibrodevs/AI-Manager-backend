"""Telephony core: routing, admission, line limits, call lifecycle and signed events (TEL 07–14, TEL 20).

The voice gateway (SIP/PBX + media) is an external process. It talks to this module only through
signed HTTP requests. The gateway never chooses a company: the company comes from the dialed number
and the configured SIP trunk, checked here.
"""

import hashlib
import hmac
import logging
import secrets
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone as dt_timezone
from math import ceil

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework import status

from . import models as m
from .middleware import set_tenant
from .isolation import tenant_cache_key
from .serializers import phone as normalize_phone

log = logging.getLogger("core.telephony")

SCHEMA_VERSION = 2
FRESHNESS_S = 300
SESSION_TTL = timedelta(hours=2)
LEASE_TTL = timedelta(seconds=180)
ADMISSION_CACHE_S = 10  # TEL 08: a switch change applies to new calls within 10 seconds.
OPEN_STATES = ["received", "connecting", "active", "transferring"]
TERMINAL_STATES = ["ended", "failed"]
KB_COMPLETENESS_MIN = 70
EVENT_KINDS = {
    "call.received": ([], None),
    "call.connecting": (["received"], "connecting"),
    "call.active": (["received", "connecting", "transferring"], "active"),
    "call.transferring": (["active"], "transferring"),
    "call.ended": (OPEN_STATES, "ended"),
    "call.failed": (OPEN_STATES, "failed"),
}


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
    moderation = m.Moderation.objects.filter(company=company).order_by("-created_at").first()
    if not moderation or moderation.status != "approved":
        reasons.append("moderation_pending")
    subscription = m.Subscription.objects.filter(company=company).order_by("-period_end").first()
    if not subscription or not subscription.paid or subscription.period_end <= now:
        reasons.append("billing_inactive")
    published = m.Questionnaire.objects.filter(company=company, status="published").first()
    if not published or published.completeness < KB_COMPLETENESS_MIN:
        reasons.append("kb_incomplete")
    return reasons, published, subscription


def cached_admission(company):
    key = tenant_cache_key(company.pk, "voice-admission")
    cached = cache.get(key)
    if cached is not None:
        return cached
    reasons, published, subscription = admission_reasons(company)
    result = {
        "reasons": reasons,
        "kbVersion": published.version if published else None,
        "linesTotal": subscription.lines_total if subscription else 0,
        "greeting": (published.fields or {}).get("style.greeting", "") if published else "",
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
    )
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
        if locked.status in ("closed", "suspended") or locked.archived_at:
            return {"allowed": False, "reason": "company_inactive"}
        admission = cached_admission(locked)
        existing = m.Call.objects.filter(company=locked, external_id=external_id).first()
        if existing:
            if existing.state in TERMINAL_STATES:
                return {"allowed": False, "reason": "call_finished", "callId": str(existing.pk)}
            # Gateway retry of the same call: rotate the token, keep the one call row.
            existing.session_token_hash = sha256(token)
            existing.session_expires_at = now + SESSION_TTL
            existing.lease_expires_at = now + LEASE_TTL
            existing.save(update_fields=["session_token_hash", "session_expires_at", "lease_expires_at"])
            return _route_answer(locked, existing, token, admission)

        reasons = list(admission["reasons"])
        from .platform5.plans_guard import PlanDenied, QuotaExceeded, ensure_capability, ensure_limit
        try:
            entitlement=ensure_capability(locked.pk,"features","phone",lock=False)
            if entitlement:
                ensure_capability(locked.pk,"channels","phone",lock=False)
                ensure_limit(locked.pk,"lines",lock=False,access=entitlement)
                ensure_limit(locked.pk,"minutes",lock=False,access=entitlement)
        except PlanDenied:
            reasons.insert(0,"plan_phone_disabled")
        except QuotaExceeded:
            reasons.insert(0,"plan_phone_limit")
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


def _route_answer(company, call, token, admission):
    return {
        "allowed": True,
        "reason": "",
        "companyId": str(company.pk),
        "numberId": str(call.number_id),
        "callId": str(call.pk),
        "sessionToken": token,
        "kbVersion": admission["kbVersion"],
        "greeting": admission["greeting"],
    }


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
    from .assistant import run_voice_turn

    text = str(data.get("message", "")).strip()
    if not 1 <= len(text) <= 1000:
        raise ValidationError({"detail": "Сообщение должно содержать от 1 до 1000 символов."})
    turn_id = str(data.get("turnId") or "")
    if not 8 <= len(turn_id) <= 80:
        raise ValidationError({"detail": "Некорректный turnId."})
    call = authorize_session(call_id, token)
    with transaction.atomic():
        set_tenant(call.company_id)
        company = m.Company.objects.filter(pk=call.company_id, archived_at__isnull=True).exclude(status__in=("closed", "suspended")).first()
        if company is None:
            raise PermissionDenied("Компания недоступна.")
        conv = call.conversation
        if conv is None:
            conv = m.Conversation.objects.create(company=company, channel="phone", external_id=call.external_id or str(call.pk))
            call.conversation = conv
            call.save(update_fields=["conversation"])
    # The model runs outside any transaction; the orchestrator opens its own short ones (AI 05).
    reply = run_voice_turn(company, call.pk, conv.pk, text, turn_id)
    with transaction.atomic():
        set_tenant(call.company_id)
        m.Call.objects.filter(pk=call.pk).update(lease_expires_at=timezone.now() + LEASE_TTL)
    return reply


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


def _finish_call(call, target, occurred, reason, outcome):
    if call.state in TERMINAL_STATES:
        return
    call.state = target
    call.ended_at = occurred
    call.end_reason = reason or ("provider" if target == "failed" else "normal")
    if call.connected_at:
        duration = max(0, int((occurred - call.connected_at).total_seconds()))
    else:
        duration = 0  # unanswered or cancelled: no billed seconds
    call.duration_s = duration
    call.billed_seconds = _billed_seconds(duration)
    if outcome in {"lead_created", "transferred", "no_result", "dropped", "missed"}:
        call.outcome = outcome
    call.session_token_hash = ""
    call.session_expires_at = None
    call.lease_expires_at = None


# ---- lease sweeper (TEL 20) --------------------------------------------------

def expire_stale_calls(now=None):
    """Frees lines of calls whose gateway stopped renewing the lease. Runs from beat (TEL 20).
    Select only stale rows, then write each result inside its own company's RLS scope."""
    from .gateway6.events import call_lifecycle
    from .platform5.access import company_scope

    now = now or timezone.now()
    finished = 0
    with transaction.atomic():
        _set_guc("app.voice_sweeper", "on")
        expired = list(m.Call.objects.select_for_update().filter(
            state__in=OPEN_STATES, lease_expires_at__lt=now
        ))
        _set_guc("app.voice_sweeper", "off")
        for call in expired:
            call.state = "failed"
            call.end_reason = "gateway_lost"
            call.ended_at = call.lease_expires_at
            call.session_token_hash = ""
            call.session_expires_at = None
            if call.connected_at:
                call.duration_s = max(0, int((call.ended_at - call.connected_at).total_seconds()))
                call.billed_seconds = _billed_seconds(call.duration_s)
            call.lease_expires_at = None
            # The terminal image is no longer visible to the sweeper policy.
            # Use the tenant of the previously locked row, never callback data.
            with company_scope(call.company_id):
                call.save()
                call_lifecycle(call, finished=True, missed=call.connected_at is None, occurred_at=call.ended_at)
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
BUSY_MESSAGE = "Сейчас все заняты."


def record_transfer_result(call, transfer_id, result, wait_ms):
    """Saves the gateway's outcome. A callback lead is created and saved before the caller hears
    that it exists (TEL 18). Replays return the stored outcome."""
    from .assistant import _create_lead_from_dialog

    if result not in TRANSFER_RESULTS:
        raise ValidationError("Некорректный результат перевода.")
    attempt = m.CallTransfer.objects.select_for_update().filter(call=call, pk=transfer_id).first()
    if attempt is None:
        raise VoiceError({"detail": "Перевод не найден.", "reason": "transfer_not_found"})
    if attempt.status not in ("requested", "dialing"):
        return {"status": attempt.status, "replayed": True, "message": "", "leadNumber": attempt.lead.number if attempt.lead else None}
    now = timezone.now()
    attempt.wait_ms = max(0, int(wait_ms or 0))
    attempt.ended_at = now
    if result == "answered":
        attempt.status = "answered"
        attempt.answered_at = now
        attempt.save()
        from .gateway6.events import call_lifecycle
        call_lifecycle(call, transferred=True, occurred_at=now, transfer_key=attempt.pk)
        return {"status": "answered", "message": "", "leadNumber": None, "needsPhone": False}
    attempt.status = result
    conv = call.conversation
    if conv is None:
        conv = m.Conversation.objects.create(company=call.company, channel="phone", external_id=call.external_id or str(call.pk))
        call.conversation = conv
        call.save(update_fields=["conversation"])
    if call.caller:
        created, lead = _create_lead_from_dialog(
            {"company_id": call.company_id}, conv, "callback", call.caller, "", "",
            f"Перевод не удался: {result}", "", priority="urgent",
        )
        attempt.lead = lead
        message = f"{BUSY_MESSAGE} Заявка №{created['leadNumber']} создана, администратор свяжется с вами."
        needs_phone = False
        lead_number = created["leadNumber"]
    else:
        message = f"{BUSY_MESSAGE} Назовите, пожалуйста, номер телефона, и администратор свяжется с вами."
        needs_phone = True
        lead_number = None
    attempt.save()
    return {"status": result, "message": message, "leadNumber": lead_number, "needsPhone": needs_phone}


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
