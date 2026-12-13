"""Durable idempotent job and delivery outcomes; no provider implicitly enabled."""
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import timedelta
import json
import logging
import re

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ..middleware import set_tenant
from ..models import Company
from .models_delivery import DeliveryJob, DeliveryTransition


log = logging.getLogger(__name__)
MAX_ATTEMPTS = 5
LEASE = timedelta(seconds=90)
CODE = re.compile(r"^[a-zA-Z0-9_.:-]{1,80}$")
HANDLERS = {}
LOCAL_PREPARERS = {}
REF = re.compile(r"^[a-zA-Z0-9_./:=+-]{1,160}$")


@dataclass(frozen=True)
class Outcome:
    status: str
    detail: str = ""
    provider_ref: str = ""

    @classmethod
    def saved(cls, detail="", provider_ref=""): return cls("saved",detail,provider_ref)
    @classmethod
    def accepted(cls, detail="", provider_ref=""): return cls("accepted",detail,provider_ref)
    @classmethod
    def delivered(cls, detail="", provider_ref=""): return cls("delivered",detail,provider_ref)
    @classmethod
    def unknown(cls, detail="", provider_ref=""): return cls("unknown",detail,provider_ref)
    @classmethod
    def dead(cls, detail="", provider_ref=""): return cls("dead",detail,provider_ref)
    @classmethod
    def blocked(cls, detail="", provider_ref=""): return cls("blocked",detail,provider_ref)
    @classmethod
    def suppressed(cls, detail="", provider_ref=""): return cls("suppressed",detail,provider_ref)


class RetryableDelivery(Exception):
    """Use only when confirmed not accepted, or a provider dedupes this event ID."""


def handler(kind, *, external=False, prepare=None):
    """Optional local preparation runs without DB locks and has no side effects.

    Its result is held in memory, never copied to the queue. The normal
    transactional handler commits the result or handles exhausted retries.
    """
    if external and prepare is not None:
        raise ValueError("External operations cannot use replayable local preparation")

    def register(fn):
        if kind in HANDLERS and HANDLERS[kind][0] != fn:
            raise ValueError("Duplicate kind")
        HANDLERS[kind] = (fn,external)
        if prepare is not None:
            LOCAL_PREPARERS[kind] = prepare
        return fn
    return register


def code(raw):
    return raw if isinstance(raw,str) and CODE.fullmatch(raw) else "unspecified"


def transition(job, outcome, *, available_at=None, lease_until=None):
    ref = outcome.provider_ref if isinstance(outcome.provider_ref,str) and REF.fullmatch(outcome.provider_ref) else job.provider_ref
    if outcome.status == "delivered" and not ref:
        outcome = Outcome.unknown("missing_delivery_evidence")
    if outcome.status == "accepted" and not ref:
        outcome = Outcome.unknown("missing_acceptance_reference")
    result_code = code(outcome.detail) if outcome.detail else ""
    job.status, job.result_code, job.provider_ref = outcome.status,result_code,ref
    job.lease_until = lease_until
    if available_at is not None:
        job.available_at = available_at
    job.save(update_fields=["status","result_code","provider_ref","lease_until","available_at","attempts","updated_at"])
    DeliveryTransition.objects.create(company_id=job.company_id,job=job,status=job.status,detail=result_code,attempt=job.attempts)
    if job.status in ("unknown", "dead") and job.kind == "inbox.provider_reply":
        from core.gateway6.events import domain_emit
        domain_emit(job.company_id, "integration.failed", job.pk, key=job.pk)
    if job.status in ("accepted", "delivered") and job.kind in ("inbox.widget_reply", "inbox.provider_reply"):
        from core.models import Message
        from core.gateway6.events import domain_emit
        msg = Message.objects.filter(company_id=job.company_id, pk=job.payload.get("message_id"),
                                     direction="out", author="operator").only("id","conversation_id").first()
        if msg:
            domain_emit(job.company_id, "message.sent", msg.pk, key=msg.pk, conversation_id=msg.conversation_id)


def enqueue(company_id, kind, idempotency_key, payload, *, not_before=None):
    """Caller must scope tenant transaction. Reuse keys only for equivalent events."""
    if not transaction.get_connection().in_atomic_block:
        raise ValueError("enqueue requires an atomic company transaction")
    if not isinstance(kind,str) or len(kind)>60 or not CODE.fullmatch(kind):
        raise ValueError("Invalid delivery kind")
    if not isinstance(idempotency_key,str) or not idempotency_key or len(idempotency_key)>180:
        raise ValueError("Invalid delivery key")
    if not isinstance(payload,dict) or len(json.dumps(payload,ensure_ascii=False).encode())>8192:
        raise ValueError("Use an object of at most 8 KiB; store domain records separately")
    row, created = DeliveryJob.objects.get_or_create(company_id=company_id,idempotency_key=idempotency_key,
        defaults={"kind":kind,"payload":payload,"available_at":not_before or timezone.now()})
    if not created:
        # Correlation is tracing metadata, not recipient/content identity.
        # Keep the first durable chain if the same fanout is referenced again.
        tracing = {"chain","conversation"} if kind=="notification.fanout" else set()
        existing = {k:v for k,v in row.payload.items() if k not in tracing}
        requested = {k:v for k,v in payload.items() if k not in tracing}
        if row.kind != kind or existing != requested:
            raise ValueError("Delivery key already identifies a different tenant event")
    if created:
        DeliveryTransition.objects.create(company_id=company_id,job=row,status="queued")
    return row


def attempt(job, fn, *, transactional=True):
    try:
        with transaction.atomic() if transactional else nullcontext():
            result = fn(job)
        return result if isinstance(result,Outcome) and result.status in (
            "saved","accepted","delivered","dead","unknown","blocked","suppressed"
        ) else Outcome.unknown("unclassified_result"), None
    except RetryableDelivery as exc:
        detail = code(exc.args[0]) if exc.args else "retryable"
        if job.attempts >= MAX_ATTEMPTS:
            return Outcome.dead(detail), None
        return Outcome("retrying",detail),timezone.now()+timedelta(seconds=min(1800,15*2**(job.attempts-1)))
    except Exception:
        # External acknowledgment may have been lost. Do not retry blindly.
        log.warning("Delivery result unknown for job %s",job.pk)
        return Outcome.unknown("unclassified_delivery_failure"),None


def load_handlers():
    from . import inbox_dispatch, notifications, phone_delivery  # noqa: F401
    from core.gateway6 import events  # noqa: F401
    from core import business_knowledge_worker, business_service_import  # noqa: F401
    from core.platform5 import analytics_jobs  # noqa: F401


def process_next(company_id, *, include_gateway_events=False, prefer_gateway_events=False):
    """One due job, oldest due first. Local writes/ack use one transaction."""
    load_handlers()
    now = timezone.now()
    external = None
    with transaction.atomic():
        set_tenant(company_id)
        company = Company.objects.select_for_update().filter(pk=company_id,archived_at__isnull=True).exclude(status="closed").first()
        if not company:
            return False
        for expired in DeliveryJob.objects.select_for_update().filter(company=company,status="processing",lease_until__lte=now):
            if expired.kind not in LOCAL_PREPARERS:
                transition(expired,Outcome.unknown("lease_expired_provider_state_unknown"))
            elif expired.attempts < MAX_ATTEMPTS:
                # Only side-effect-free local work may be safely repeated.
                transition(expired, Outcome("retrying", "local_lease_expired"), available_at=now)
            else:
                finish, _ = HANDLERS[expired.kind]
                transition(expired, finish(expired, None))
        if DeliveryJob.objects.filter(company=company,status="processing").exists():
            return False
        due = DeliveryJob.objects.select_for_update().filter(company=company,status__in=("queued","retrying"),
               available_at__lte=now).order_by("available_at","created_at","id")
        if prefer_gateway_events and include_gateway_events:
            job = due.filter(kind="gateway6.event").first() or due.exclude(kind="gateway6.event").first()
        else:
            job = due.exclude(kind="gateway6.event").first()
            if not job and include_gateway_events:
                job = due.filter(kind="gateway6.event").first()
        if not job:
            return False
        fn, external = HANDLERS.get(job.kind,(None,False))
        if fn is None:
            transition(job,Outcome.blocked("handler_unconfigured"))
            return True
        if external and not getattr(settings,"COMMUNICATIONS_OUTBOUND_ENABLED",False):
            transition(job,Outcome.blocked("external_transport_disabled"))
            return True
        job.attempts += 1
        transition(job,Outcome("processing"),lease_until=now+LEASE)
        prepare = LOCAL_PREPARERS.get(job.kind)
        if not external and prepare is None:
            result, due = attempt(job,fn)
            transition(job,result,available_at=due)
            return True
        claim = job.pk, job.attempts
    with transaction.atomic():
        set_tenant(company_id)
        active = DeliveryJob.objects.filter(company_id=company_id,pk=claim[0],status="processing",attempts=claim[1]).first()
    if not active:
        return True
    if prepare is not None:
        # Parsing cannot block a deletion or hold the company lock. If the
        # process is stopped here, only the unexpired, current attempt can
        # commit; the worker can reclaim a stale, purely local preparation.
        prepared = prepare(active)
        with transaction.atomic():
            set_tenant(company_id)
            Company.objects.select_for_update().filter(pk=company_id).first()
            retained = DeliveryJob.objects.select_for_update().filter(
                company_id=company_id, pk=claim[0], status="processing",
                attempts=claim[1], lease_until__gt=timezone.now()).first()
            if retained:
                transition(retained, fn(retained, prepared))
        return True
    # External handlers enforce their own channel approval. Use the durable
    # job UUID as the provider idempotency key where officially supported.
    # Provider handler takes its own short scoped transaction for authorization
    # and releases it before any approved external call.
    result, due = attempt(active,fn,transactional=False)
    with transaction.atomic():
        set_tenant(company_id)
        retained = DeliveryJob.objects.select_for_update().filter(company_id=company_id,pk=claim[0],status="processing",attempts=claim[1]).first()
        if retained:
            transition(retained,result,available_at=due)
    return True


@transaction.atomic
def record_receipt(company_id, job_id, outcome, *, provider_ref="", detail=""):
    """Only call from an adapter after authenticating its provider evidence."""
    set_tenant(company_id)
    job = DeliveryJob.objects.select_for_update().filter(company_id=company_id,pk=job_id).first()
    if not job:
        return None
    if not REF.fullmatch(provider_ref or ""):
        raise ValueError("A provider correlation reference is required")
    if job.provider_ref and job.provider_ref != provider_ref:
        raise ValueError("Receipt reference does not match delivery")
    state = outcome.status if isinstance(outcome,Outcome) else outcome
    if state not in ("accepted","delivered","unknown","dead"):
        raise ValueError("Unrecognised provider receipt status")
    if job.status in ("delivered","dead") or job.status == state:
        return job
    widget_ack = (job.kind == "inbox.widget_reply" and state == "delivered"
                  and job.status in ("queued","saved") and provider_ref.startswith("widget:"))
    if not widget_ack and job.status not in ("processing","accepted","unknown"):
        raise ValueError("The job has no pending provider confirmation")
    transition(job,Outcome(state,detail,provider_ref))
    return job
