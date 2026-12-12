"""Fail-closed, tenant-bound gateway for explicit isolated synthetic validation."""
import json
import re
from contextlib import contextmanager
from datetime import timedelta
from time import monotonic
from uuid import UUID, uuid4

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException
from rest_framework.renderers import JSONRenderer

from .. import models as m
from ..auth import cipher
from ..platform5.access import _setting, company_scope
from ..platform5.plans_guard import current, is_active
from .events import event_context, latest_events
from .models import GatewayAudit, GatewayCall, GatewayConsent, GatewaySession, GatewayTenantPolicy
from .types import Context


MAX_ARGUMENT_BYTES = 16384
MAX_OUTPUT_BYTES = 32768
MAX_AUDIT = 500
MAX_CALLS = 120
NAME = re.compile(r"^[a-z][a-z0-9_]{1,44}$")
KEY = re.compile(r"^[A-Za-z0-9_-]{8,96}$")
ENABLED_MODES = {"leads", "consultation", "booking", "semi"}
BOOKINGS = {"create_booking", "reschedule_booking", "cancel_booking", "add_to_waitlist"}
COMMUNICATES = {"save_message", "transfer_to_operator", "request_callback", "send_notification"}


class GatewayError(APIException):
    def __init__(self, status, code):
        self.status_code = status
        messages = {
            "gateway_invalid": "Проверьте операцию и формат её параметров.",
            "gateway_denied": "Операция недоступна текущей сессии.",
            "gateway_mode_denied": "Операция отключена настройками ассистента.",
            "gateway_plan_denied": "Операция недоступна по тарифу.",
            "gateway_consent_required": "Нет действующего согласия для этого тестового диалога.",
            "gateway_not_found": "Ресурс не найден.",
            "gateway_conflict": "Операцию нельзя завершить в текущем состоянии.",
            "gateway_replay_unavailable": "Операция уже выполнена, сохранённый ответ больше недоступен.",
            "gateway_limit": "Достигнуто безопасное ограничение вызовов.",
            "gateway_unavailable": "Шлюз недоступен; реальный AI не подключён.",
        }
        super().__init__(messages[code], code=code)


def fail(status, code):
    raise GatewayError(status, code)


def operations():
    from .ops_business import OPERATIONS as business
    from .ops_comms import OPERATIONS as comms
    from .ops_info import OPERATIONS as info

    if len(set(business) | set(comms) | set(info)) != len(business) + len(comms) + len(info):
        raise RuntimeError("Duplicate registered gateway operation")
    return {**info, **business, **comms}


def globally_enabled():
    return getattr(settings, "GATEWAY6_SYNTHETIC_ENABLED", False) is True


def uuid_arg(value):
    try:
        return UUID(str(value))
    except (ValueError, TypeError, AttributeError):
        fail(400, "gateway_invalid")


def digest(label, value):
    return salted_hmac(f"core.gateway6.{label}", value, algorithm="sha256").hexdigest()


@contextmanager
def bound_owner(actor, company_id, auth_session_id, *, lock=True):
    uid = getattr(actor, "pk", None)
    if not uid or not auth_session_id:
        fail(403, "gateway_denied")
    company_id, auth_session_id = uuid_arg(company_id), uuid_arg(auth_session_id)
    # Establish the account for restricted RLS membership SELECT first. Tenant
    # scope is granted only after a confirmed membership selects that company.
    with _setting("app.user_id", uid):
        actor = get_user_model().objects.filter(pk=uid, is_active=True).first()
        if actor is None:
            fail(403, "gateway_denied")
        member_q = m.Membership.objects.filter(user=actor, company_id=company_id, role="owner", disabled_at=None, removed_at=None)
        if not member_q.exists():
            fail(404, "gateway_not_found")
        with company_scope(company_id):
            companies = m.Company.objects.select_for_update() if lock else m.Company.objects
            company = companies.filter(pk=company_id, archived_at=None).exclude(status__in=("closed", "suspended")).first()
            member = (member_q.select_for_update() if lock else member_q).first()
            if company is None or member is None:
                fail(404, "gateway_not_found")
            now = timezone.now()
            auth_q = m.AccessSession.objects.select_for_update() if lock else m.AccessSession.objects
            auth = auth_q.filter(pk=auth_session_id, user=actor, revoked_at=None, expires_at__gt=now, mfa_verified=True,
                                 mfa_verified_at__gt=now - timedelta(minutes=10)).first()
            if auth is None or not m.MFADevice.objects.filter(user=actor, confirmed=True).exists():
                fail(403, "gateway_denied")
            yield company, actor, member, auth, now


def versions(company_id):
    config = m.AssistantConfigurationVersion.objects.filter(company_id=company_id).order_by("-version").first()
    knowledge = m.Questionnaire.objects.filter(company_id=company_id, status="published", published_at__isnull=False).order_by("-version").first()
    return config, knowledge


def assert_policy(company, operation=None, capability=None):
    if not globally_enabled() or not GatewayTenantPolicy.objects.filter(company=company, synthetic_enabled=True).exists():
        fail(503, "gateway_unavailable")
    if company.status != "active":
        fail(403, "gateway_denied")
    config, _ = versions(company.pk)
    mode = (config.configuration or {}).get("mode") if config else None
    if mode not in ENABLED_MODES or (operation in BOOKINGS and mode not in ("booking", "semi")):
        fail(403, "gateway_mode_denied")
    plan = current(company.pk)
    if (not is_active(plan) or plan.version.limits.get("apiAccess") is not True
            or mode not in plan.version.limits.get("assistantModes", [])):
        fail(403, "gateway_plan_denied")
    if capability and capability not in plan.version.limits.get("features", []):
        fail(403, "gateway_plan_denied")
    return plan


def assert_consent(company, conversation, actor, now):
    # A consent row is created by approved isolated provisioning, never by
    # model input or by gateway HTTP methods.
    if not GatewayConsent.objects.select_for_update().filter(
        company=company, conversation=conversation, granted_by=actor, revoked_at=None, expires_at__gt=now,
    ).exists():
        fail(403, "gateway_consent_required")


def audit(company, actor, operation, started, *, session=None, status, code=""):
    GatewayAudit.objects.create(company=company, actor=actor, session=session, operation=operation,
                                status=status, code=code, duration_ms=min(60000, max(0, int((monotonic() - started) * 1000))))
    overflow = list(GatewayAudit.objects.filter(company=company).order_by("-created_at", "-pk").values_list("pk", flat=True)[MAX_AUDIT:MAX_AUDIT + 10])
    if overflow:
        GatewayAudit.objects.filter(company=company, pk__in=overflow).delete()


def _start_or_resume(company, actor, auth, now, conversation_id, consent_id):
    if (conversation_id is None) == (consent_id is None):
        fail(400, "gateway_invalid")
    plan = assert_policy(company)
    new_sid = uuid4()
    if consent_id is not None:
        grant = GatewayConsent.objects.select_for_update().filter(
            pk=uuid_arg(consent_id), company=company, granted_by=actor, allow_create_dialog=True,
        ).first()
        if grant is None:
            fail(404, "gateway_not_found")
        if grant.revoked_at or grant.expires_at <= now:
            fail(403, "gateway_consent_required")
        conversation_id = grant.conversation_id
        if conversation_id is None:
            if "widget" not in plan.version.limits.get("channels", []) or "widget" not in plan.version.limits.get("features", []):
                fail(403, "gateway_plan_denied")
            from ..communications.inbox import start_thread
            with event_context(new_sid):
                conversation_id = start_thread(company.pk, "widget", f"gateway6-consent:{grant.pk}").pk
            grant.conversation_id = conversation_id
            grant.save(update_fields=["conversation"])
    convo = m.Conversation.objects.select_for_update().filter(pk=uuid_arg(conversation_id), company=company).first()
    if convo is None:
        fail(404, "gateway_not_found")
    assert_consent(company, convo, actor, now)
    if convo.channel not in plan.version.limits.get("channels", []):
        fail(403, "gateway_plan_denied")
    session = GatewaySession.objects.filter(company=company, conversation=convo).first()
    if session and session.actor_id != actor.pk:
        fail(404, "gateway_not_found")
    expiry = min(auth.expires_at, now + timedelta(minutes=10))
    if session and (session.auth_session_id != auth.pk or session.expires_at <= now):
        # Preserve the original stable session/ledger and never take over a
        # session still bound to a live authentication.
        if convo.state == "closed" or m.AccessSession.objects.select_for_update().filter(
            pk=session.auth_session_id, revoked_at=None, expires_at__gt=now,
        ).exists():
            fail(409, "gateway_conflict")
        session.auth_session = auth
        session.expires_at = expiry
        session.save(update_fields=["auth_session", "expires_at"])
    if session is None:
        if convo.state == "closed":
            fail(409, "gateway_conflict")
        session = GatewaySession.objects.create(
            pk=new_sid, company=company, conversation=convo, actor=actor, auth_session=auth, expires_at=expiry,
        )
    return session


def start_dialog(*, actor, company_id, auth_session_id, conversation_id=None, consent_id=None):
    started = monotonic()
    error, session, response = None, None, None
    with bound_owner(actor, company_id, auth_session_id) as (company, actor, member, auth, now):
        try:
            with transaction.atomic():
                session = _start_or_resume(company, actor, auth, now, conversation_id, consent_id)
                response = {"sessionId": session.pk, "conversationId": session.conversation_id, "expiresAt": session.expires_at,
                            "providerStatus": "not_connected", "mode": "synthetic"}
        except (APIException, IntegrityError, Http404) as exc:
            error = _mapped(exc)
        except Exception:
            error = GatewayError(503, "gateway_unavailable")
        audit(company, actor, "start_dialog", started, session=session,
              status="rejected" if error else "succeeded", code=error.get_codes() if error else "")
    if error:
        raise error
    return response


def _json_size(arguments):
    try:
        if not isinstance(arguments, dict):
            fail(400, "gateway_invalid")
        raw = json.dumps(arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        if len(raw.encode("utf-8")) > MAX_ARGUMENT_BYTES:
            fail(400, "gateway_invalid")
        return raw
    except (TypeError, ValueError, OverflowError, RecursionError):
        fail(400, "gateway_invalid")


def _mapped(exc):
    if isinstance(exc, GatewayError):
        return exc
    if isinstance(exc, Http404):
        return GatewayError(404, "gateway_not_found")
    if isinstance(exc, IntegrityError):
        return GatewayError(409, "gateway_conflict")
    status = getattr(exc, "status_code", 503)
    code = {
        400: "gateway_invalid", 401: "gateway_denied", 403: "gateway_denied",
        404: "gateway_not_found", 409: "gateway_conflict", 429: "gateway_limit",
    }.get(status, "gateway_unavailable")
    return GatewayError(status if status in (400, 401, 403, 404, 409, 429) else 503, code)


def _run(operation, op, args, idempotency_key, ctx, session, plan):
    raw = _json_size(args)
    if op.mutates and (not isinstance(idempotency_key, str) or not KEY.fullmatch(idempotency_key)):
        fail(400, "gateway_invalid")
    if not op.mutates and idempotency_key is not None:
        fail(400, "gateway_invalid")
    key_tag = digest("key", idempotency_key) if op.mutates else None
    arguments_tag = digest("arguments", raw)
    if op.mutates:
        prior = GatewayCall.objects.filter(company=ctx.company, session=session, key_tag=key_tag).first()
        if prior:
            if prior.operation != operation or prior.arguments_tag != arguments_tag:
                fail(409, "gateway_conflict")
            try:
                data = json.loads(cipher().decrypt(prior.result_sealed.encode(), ttl=1200))
            except (InvalidToken, ValueError, UnicodeError):
                fail(409, "gateway_replay_unavailable")
            return data, True
    if ctx.conversation.state == "closed":
        fail(409, "gateway_conflict")
    if ctx.conversation.channel not in plan.version.limits.get("channels", []):
        fail(403, "gateway_plan_denied")
    if op.mutates and GatewayCall.objects.filter(company=ctx.company, session=session).count() >= MAX_CALLS:
        fail(429, "gateway_limit")
    validator = op.input_serializer(data=args)
    if set(args) - set(validator.fields):
        fail(400, "gateway_invalid")
    validator.is_valid(raise_exception=True)
    with event_context(ctx.session_id, ctx.conversation.pk):
        result = op.handler(ctx, validator.validated_data)
    if not isinstance(result, dict):
        fail(503, "gateway_unavailable")
    validated = op.output_serializer(instance=result).data
    encoded = JSONRenderer().render(validated)
    if len(encoded) > MAX_OUTPUT_BYTES:
        fail(503, "gateway_unavailable")
    if op.mutates:
        GatewayCall.objects.create(company=ctx.company, session=session, key_tag=key_tag, operation=operation,
                                   arguments_tag=arguments_tag, result_sealed=cipher().encrypt(encoded).decode(),
                                   result_size=len(encoded))
    return json.loads(encoded), False


def invoke(*, actor, company_id, session_id, operation, arguments, auth_session_id, idempotency_key=None):
    started = monotonic()
    error, session, result, replayed = None, None, {}, False
    safe_name = "unknown_operation"
    with bound_owner(actor, company_id, auth_session_id) as (company, actor, member, auth, now):
        try:
            if not isinstance(operation, str) or not NAME.fullmatch(operation):
                fail(400, "gateway_invalid")
            op = operations().get(operation)
            if not op:
                fail(400, "gateway_invalid")
            safe_name = operation
            session = GatewaySession.objects.filter(pk=uuid_arg(session_id), company=company, actor=actor,
                                                    auth_session=auth, expires_at__gt=now).first()
            if session is None:
                fail(404, "gateway_not_found")
            # Keep the company -> scoped conversation order used by business writes.
            convo = m.Conversation.objects.select_for_update().filter(pk=session.conversation_id, company=company).first()
            if convo is None:
                fail(404, "gateway_not_found")
            plan = assert_policy(company, operation, op.capability)
            assert_consent(company, convo, actor, now)
            if convo.channel not in plan.version.limits.get("channels", []):
                fail(403, "gateway_plan_denied")
            recent_calls = GatewayAudit.objects.filter(company=company, session=session, created_at__gt=now - timedelta(minutes=1))
            if recent_calls.count() >= MAX_CALLS:
                fail(429, "gateway_limit")
            ctx = Context(company, actor, member, convo, session.pk, now)
            # Failed validation/business operation and serialization must roll back
            # their domain writes, but an allowlisted audit code still commits.
            with transaction.atomic():
                result, replayed = _run(operation, op, arguments, idempotency_key, ctx, session, plan)
        except (APIException, IntegrityError, Http404) as exc:
            error = _mapped(exc)
        except Exception:  # provider/handler details do not enter response or persistent audit
            error = GatewayError(503, "gateway_unavailable")
        if not error or error.get_codes() != "gateway_limit":
            audit(company, actor, safe_name, started, session=session, status=(
                "rejected" if error else "replayed" if replayed else "succeeded"), code=error.get_codes() if error else "")
    if error:
        raise error
    return {"sessionId": session.pk, "operation": safe_name, "result": result, "replayed": replayed, "mode": "synthetic"}


def status(*, actor, company_id, auth_session_id):
    with bound_owner(actor, company_id, auth_session_id, lock=False) as (company, actor, member, auth, now):
        config, knowledge = versions(company.pk)
        events = GatewayAudit.objects.filter(company=company).order_by("-created_at", "-pk")[:20]
        return {
            "providerStatus": "not_connected",
            "syntheticEnabled": bool(globally_enabled() and GatewayTenantPolicy.objects.filter(company=company, synthetic_enabled=True).exists()),
            "assistantMode": (config.configuration or {}).get("mode") if config else None,
            "assistantConfigVersion": str(config.version) if config else None,
            "knowledgeVersion": str(knowledge.version) if knowledge else None,
            "events": latest_events(company.pk),
            "history": [{"id": event.pk, "operation": event.operation, "status": event.status, "code": event.code,
                         "at": event.created_at, "timelineId": event.session_id} for event in events],
        }
