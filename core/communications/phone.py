"""Pre-AI human telephony boundary. No provider/media network calls in this module."""
import hashlib
import json
import os
import re
from collections import Counter
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from core import models as m, services as s
from core.middleware import set_tenant
from core.serializers import phone
from core.telephony import _resolve_number, verify_service_request
from .models_phone import PhoneCallback, PhoneLeg, PhonePolicy


OPEN = ("received", "connecting", "active", "transferring")
TERMINAL = ("ended", "failed")
OUTCOME = {
    "answered": ("active", "no_result", ""), "transfer_started": ("transferring", "no_result", ""),
    "transferred": ("active", "transferred", ""), "completed": ("ended", "resolved", "completed"),
    "missed": ("ended", "missed", "no_answer"), "failed": ("failed", "failed", "connection_failed"),
    "voicemail": ("ended", "voicemail", "voicemail"), "callback": ("ended", "missed", "callback_requested"),
}


class ReusedPhoneEvent(APIException):
    status_code = 409
    default_code = "phone_event_conflict"
    default_detail = "Идентификатор события уже использован."


def synthetic_allowed():
    return settings.DEBUG and os.environ.get("STAGE4_PHONE_SYNTHETIC") == "1"


def gateway_verified(request):
    raw = request.body
    key = verify_service_request(request, "POST", request.path, raw)
    if not m.ServiceCredential.objects.filter(key_id=key, scope="phone-human", revoked_at=None).exists():
        raise PermissionDenied("Доступ запрещён.")
    # TLS client/gateway sharing does not grant other trunks. The deploy
    # allowlist is server-owned and cannot be edited by a tenant endpoint.
    try:
        allowed = json.loads(os.environ.get("STAGE4_PHONE_GATEWAYS_JSON", "{}"))
        trunks = allowed.get(key, []) if isinstance(allowed, dict) else []
        data = request.data
        trunk = data.get("trunkId") if isinstance(data, dict) else None
        if not isinstance(trunks, list) or not isinstance(trunk, str) or trunk not in trunks:
            raise PermissionDenied("Доступ запрещён.")
    except (TypeError, ValueError):
        raise PermissionDenied("Доступ запрещён.") from None


def public_number(value):
    return phone(value) if value else ""


def company_scope(number, pool):
    set_tenant(number.company_id)
    company = m.Company.objects.select_for_update().filter(pk=number.company_id, archived_at=None).exclude(
        status__in=("closed", "suspended")
    ).first()
    if not company:
        raise NotFound()
    demo_uuid = os.environ.get("STAGE4_PHONE_DEMO_TENANT", "")
    if (pool == "demo" and str(company.pk) != demo_uuid) or (pool == "work" and str(company.pk) == demo_uuid):
        raise NotFound("Линия не найдена.")
    return company


def _eligible_operator(company, number, policy):
    if not policy.operator_id:
        return None
    operator = m.Membership.objects.filter(
        company=company, user_id=policy.operator_id, disabled_at=None, removed_at=None, user__is_active=True,
    ).exclude(role="accountant").first()
    if operator and number.branch_id and operator.branch_ids and str(number.branch_id) not in operator.branch_ids:
        return None
    return operator


def route_plan(company, number, policy, source, direction, caller, external_id):
    prior = m.Call.objects.filter(company=company, external_id=external_id, number=number).first()
    if prior:
        leg = PhoneLeg.objects.filter(company=company, call=prior, source=source).first()
        if not leg or leg.direction != direction or prior.caller != caller or leg.pool != policy.pool:
            raise ReusedPhoneEvent()
        return prior, leg, False
    existing = m.Call.objects.filter(company=company, external_id=external_id).exists()
    if existing:
        raise ReusedPhoneEvent()
    from ..platform5.plans_guard import QuotaExceeded, ensure_capability, ensure_limit
    entitlement=ensure_capability(company.pk,"features","phone",lock=False)
    if entitlement:
        ensure_capability(company.pk,"channels","phone",lock=False)
        ensure_limit(company.pk,"minutes",lock=False,access=entitlement)
    # A plan change or legacy timeout may have released capacity since the
    # previous worker tick. A new arrival must not overtake a live waiter.
    _promote_waiters(company, policy.pool)
    full=False
    if entitlement:
        try:
            ensure_limit(company.pk,"lines",lock=False,access=entitlement)
        except QuotaExceeded:
            full=True
    operator = _eligible_operator(company, number, policy)
    route = policy.mode
    if (route == "operator" and not operator) or (route in ("ivr", "message", "voicemail") and not policy.asset_ref):
        route = "callback"
    active = PhoneLeg.objects.filter(company=company, pool=policy.pool, route_state="assigned", call__state__in=OPEN)
    on_line = active.filter(call__number=number).count()
    pool_limit = sum(PhonePolicy.objects.filter(company=company, pool=policy.pool)
                     .values_list("number__lines", flat=True)) or number.lines
    wait = PhoneLeg.objects.filter(company=company, pool=policy.pool, call__number=number, route_state="queued").count()
    if route == "callback":
        initial = "callback"
    elif full or on_line >= number.lines or active.count() >= pool_limit:
        initial = "queued" if wait < policy.max_queue else "callback"
        if initial == "callback":
            route = "callback"
    else:
        initial = "assigned"
    contact = m.Contact.objects.filter(company=company, phone=caller).first() if caller else None
    now = timezone.now()
    call = m.Call.objects.create(
        company=company, number=number, caller=caller, external_id=external_id,
        trunk_id=number.trunk_id, contact=contact, assignee_id=operator.user_id if operator else None,
        lease_expires_at=now + timedelta(minutes=3),
    )
    leg = PhoneLeg.objects.create(company=company, call=call, source=source, direction=direction,
                                  pool=policy.pool, route=route, route_state=initial)
    if route == "callback":
        callback_for(company, call)
    return call, leg, True


def callback_for(company, call):
    """Single durable internal task; no calls/SMS/e-mail sent."""
    existing = PhoneCallback.objects.filter(company=company, call=call).first()
    if existing:
        return existing
    lead = m.Lead.objects.filter(company=company, source="call", source_id=call.pk).first()
    if not lead and call.caller and not PhoneLeg.objects.filter(
            company=company, call=call, pool="demo").exists():
        ticket_no = company.next_lead_number
        company.next_lead_number += 1
        company.save(update_fields=["next_lead_number"])
        if not call.contact_id:
            contact, _ = m.Contact.objects.get_or_create(company=company, phone=call.caller,
                                                         defaults={"channels": ["phone"]})
            from core.business_crm import canonical_contact
            call.contact = canonical_contact(company, contact)
            call.save(update_fields=["contact"])
        lead = m.Lead.objects.create(
            company=company, number=ticket_no, title="Обратный звонок", type="callback", channel="phone",
            source="call", source_id=call.pk, contact_id=call.contact_id,
            branch_id=call.number.branch_id if call.number_id else None,
            due_at=timezone.now()+timedelta(hours=2), assignee_id=call.assignee_id,
        )
        m.LeadEvent.objects.create(company=company, lead=lead, actor_kind="service", action="created")
    return PhoneCallback.objects.create(company=company, call=call, lead=lead,
            state="open" if lead else "no_return_number")


@transaction.atomic
def receive_route(payload, *, source, tenant=None):
    pool = payload["pool"]
    if source == "synthetic" and tenant is not None:
        number = get_object_or_404(m.PhoneNumber, company=tenant, pk=payload["numberId"])
    else:
        number = _resolve_number(public_number(payload["dialed"]), payload["trunkId"])
        if not number or not number.trunk_id or number.trunk_id != payload["trunkId"]:
            raise NotFound("Линия не найдена.")
    company = company_scope(number, pool)
    config = PhonePolicy.objects.filter(company=company, number=number, pool=pool).first()
    if not config:
        if source != "synthetic" or PhonePolicy.objects.filter(company=company, number=number).exists():
            raise NotFound("Линия не настроена.")
        config = PhonePolicy(company=company, number=number, pool=pool)
    # A demo line is inbound only. Do not make a return target or link a
    # caller to a business contact, even on queue overflow or gateway loss.
    if pool == "demo" and payload["direction"] != "inbound":
        raise ValidationError({"direction": "Демолиния принимает только входящие события."})
    caller = "" if pool == "demo" else public_number(payload.get("caller", ""))
    call, leg, created = route_plan(company, number, config, source, payload["direction"],
                                   caller, payload["externalId"])
    return {"id": str(call.pk), "source": source, "dispatch": leg.route_state, "route": leg.route,
            "pool": pool, "created": created, "outboundConnection": False,
            **({"assetRef": config.asset_ref} if source == "gateway" and leg.route in ("ivr","message","voicemail") else {}),
            **({"operatorId": call.assignee_id} if source == "gateway" and leg.route == "operator" else {})}


@transaction.atomic
def receive_event(payload, *, source, tenant=None):
    if source == "synthetic" and tenant is not None:
        number = get_object_or_404(m.PhoneNumber, company=tenant, pk=payload["numberId"])
    else:
        number = _resolve_number(public_number(payload["dialed"]), payload["trunkId"])
        if not number or not number.trunk_id or number.trunk_id != payload["trunkId"]:
            raise NotFound()
    company = company_scope(number, payload["pool"])
    call = get_object_or_404(m.Call.objects.select_for_update(), company=company, number=number,
                             external_id=payload["externalId"])
    leg = get_object_or_404(PhoneLeg, company=company, call=call, source=source, pool=payload["pool"])
    key = "human:" + payload["eventId"]
    event_hash = hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()
    existing = m.CallEvent.objects.filter(company=company, event_id=key).first()
    if existing:
        if existing.body_sha256 != event_hash or existing.call_id != call.pk:
            raise ReusedPhoneEvent()
        return {"id": str(call.pk), "duplicate": True, "state": call.state}
    instant = payload.get("occurredAt") or timezone.now()
    if not call.started_at - timedelta(minutes=2) <= instant <= timezone.now() + timedelta(minutes=2):
        raise ValidationError({"occurredAt": "Время события вне допустимого диапазона."})
    event_type = payload["event"]
    next_state, outcome, end_reason = OUTCOME[event_type]
    actionable = call.state not in TERMINAL and payload["sequence"] > call.last_sequence
    if next_state in ("active", "transferring") and leg.route_state != "assigned":
        actionable = False
    if next_state == "transferring" and call.state != "active":
        actionable = False
    event = m.CallEvent.objects.create(company=company, call=call, event_id=key,
        kind="human." + event_type, schema_version=1, sequence=payload["sequence"], occurred_at=instant,
        body_sha256=event_hash, payload={}, result="processed" if actionable else "stale")
    if not actionable:
        return {"id": str(call.pk), "duplicate": False, "state": call.state, "ignored": True}
    call.state, call.last_sequence = next_state, payload["sequence"]
    if event_type in ("answered", "transferred") and not call.connected_at:
        call.connected_at = max(instant, call.started_at)
    transfer = m.CallTransfer.objects.filter(company=company, call=call, status__in=("requested","dialing")).first()
    if event_type == "transfer_started" and not transfer:
        m.CallTransfer.objects.create(company=company,call=call,status="dialing",
            target_name=call.assignee.get_full_name() if call.assignee_id else "Сотрудник",target_e164="")
    if event_type == "transferred":
        call.transferred = True
        if transfer:
            transfer.status, transfer.answered_at, transfer.ended_at = "answered", instant, instant
            transfer.save(update_fields=["status","answered_at","ended_at"])
    elif next_state in TERMINAL and transfer:
        transfer.status, transfer.ended_at = "failed", instant
        transfer.save(update_fields=["status","ended_at"])
    if next_state in TERMINAL:
        call.ended_at = max(instant, call.connected_at or call.started_at)
        call.duration_s = int((call.ended_at - call.connected_at).total_seconds()) if call.connected_at else 0
        call.outcome, call.end_reason, call.lease_expires_at = outcome, end_reason, None
        leg.route_state = "finished"
        leg.save(update_fields=["route_state"])
        if event_type in ("missed", "failed", "callback"):
            callback_for(company, call)
        # Persist actual elapsed duration before testing admission of the
        # next queued line; otherwise this call's minutes would be missed.
        call.save()
        _promote_waiters(company, leg.pool)
    else:
        call.lease_expires_at = timezone.now() + timedelta(minutes=3)
        call.save()
    if event_type == "transferred":
        from core.gateway6.events import call_lifecycle
        call_lifecycle(call, transferred=True, occurred_at=instant, transfer_key=event.pk)
    from .delivery import enqueue
    enqueue(company.pk, "phone.event", f"phone-event:{event.pk}", {"eventId": str(event.pk)})
    return {"id": str(call.pk), "duplicate": False, "state": call.state}


def _promote_waiters(company, pool):
    """Fill open positions FIFO across eligible numbers under the tenant lock.

    A plan can cap lines *across* numbers. A blocked number may not hold up
    another number with capacity. Losing the gateway releases capacity too.
    The result is an internal dispatch decision, never proof of a PBX answer.
    """
    from ..platform5.plans_guard import (
        PlanDenied, QuotaExceeded, active_lines, ensure_capability, ensure_limit,
    )

    legs = PhoneLeg.objects.filter(
        company=company, pool=pool, call__company=company, call__state__in=OPEN)
    waiting = legs.filter(
        route_state="queued", call__lease_expires_at__gt=timezone.now(),
        call__number__company=company, call__number__phonepolicy__company=company,
        call__number__phonepolicy__pool=pool,
    )
    if not waiting.exists():
        return
    try:
        access = ensure_capability(company.pk, "features", "phone", lock=False)
        if access:
            ensure_capability(company.pk, "channels", "phone", lock=False)
            ensure_limit(company.pk, "minutes", lock=False, access=access)
    except (PlanDenied, QuotaExceeded):
        return
    used = Counter(legs.filter(route_state="assigned").values_list("call__number_id", flat=True))
    pool_size = sum(PhonePolicy.objects.filter(
        company=company, pool=pool, number__company=company).values_list("number__lines", flat=True))
    free = pool_size - sum(used.values())
    limit = access.version.limits.get("lines") if access else None
    if limit is not None:
        free = min(free, limit - active_lines(company.pk))
    if free <= 0:
        return
    for leg in waiting.select_related("call__number__phonepolicy").order_by("created_at", "pk").iterator():
        number = leg.call.number
        if used[number.pk] >= number.lines:
            continue
        policy = number.phonepolicy
        if leg.route != policy.mode:
            continue
        if leg.route == "operator":
            operator = _eligible_operator(company, number, policy)
            if not operator or operator.user_id != leg.call.assignee_id:
                continue
        elif not policy.asset_ref:
            continue
        # The independent lease sweeper can finish a call without the tenant
        # lock. Recheck both the row and its deadline before assignment.
        call = m.Call.objects.select_for_update().filter(
            company=company, pk=leg.call_id, state__in=OPEN).first()
        if not call or not call.lease_expires_at or call.lease_expires_at <= timezone.now():
            continue
        leg.route_state = "assigned"
        leg.save(update_fields=["route_state"])
        used[number.pk] += 1
        free -= 1
        if not free:
            break


def recover_human_timeouts(company_id=None):
    """Run after legacy lease expiry, under an isolated worker. No credentials needed."""
    finished=0
    selected=(company_id,) if company_id else m.Company.objects.exclude(
        status__in=("closed","suspended")).values_list("pk",flat=True).iterator()
    for tenant_id in selected:
        with transaction.atomic():
            set_tenant(tenant_id)
            company=m.Company.objects.select_for_update().filter(pk=tenant_id,archived_at=None).exclude(
                status__in=("closed","suspended")).first()
            if not company: continue
            rows=PhoneLeg.objects.filter(company=company,route_state__in=("assigned","queued","callback"),
                call__state="failed",call__end_reason="gateway_lost").select_related("call")[:100]
            from .notifications import publish_notification
            for leg in rows:
                callback_for(company,leg.call)
                from core.gateway6.events import call_lifecycle
                call_lifecycle(leg.call, finished=True, missed=leg.call.connected_at is None, occurred_at=leg.call.ended_at)
                if leg.call.connected_at is None:
                    publish_notification(company.pk,"call.missed",f"call:{leg.call_id}:missed",entity_id=leg.call_id)
                leg.route_state="finished"
                leg.save(update_fields=["route_state"])
                finished+=1
            # A legacy call may have used the last plan line, or the plan may
            # have changed while a caller waited. Re-evaluate without HTTP.
            pool = "demo" if str(tenant_id) == os.environ.get("STAGE4_PHONE_DEMO_TENANT") else "work"
            _promote_waiters(company, pool)
    return finished
