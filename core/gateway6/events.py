"""Versioned metadata-only internal events, delivered by the existing durable queue."""
from contextlib import contextmanager
from contextvars import ContextVar
from hashlib import sha256
from uuid import UUID, uuid5, NAMESPACE_URL

from django.db import connection, transaction
from django.utils import timezone

from core.communications.delivery import enqueue, handler, Outcome
from .event_models import GatewayEvent

EVENTS = frozenset("""
call.started call.answered call.ended call.missed call.transferred
message.received message.sent conversation.started conversation.ended conversation.handover
lead.created lead.updated booking.created booking.cancelled booking.rescheduled slot.released
knowledge.updated knowledge.published assistant.config_updated notification.sent integration.failed
""".split())
_chain = ContextVar("gateway6_chain", default=(None,None))


@contextmanager
def event_context(correlation_id, conversation_id=None):
    token = _chain.set((correlation_id, conversation_id))
    try:
        yield
    finally:
        _chain.reset(token)


def chain():
    return _chain.get()


def bound(company_id):
    if connection.vendor != "postgresql":
        return True
    with connection.cursor() as c:
        c.execute("SELECT current_setting('app.company_id', true)")
        return c.fetchone()[0] == str(company_id)


@transaction.atomic
def emit(company_id, kind, object_id, *, key, correlation_id=None, conversation_id=None, occurred_at=None, schedule=True):
    if kind not in EVENTS:
        raise ValueError("Unsupported domain event")
    if not bound(company_id):
        raise ValueError("Gateway event requires the already authorized tenant scope")
    corr, conv = _chain.get()
    object_id = UUID(str(object_id))
    conversation_id = conversation_id or conv
    stable_key = sha256(str(key).encode()).hexdigest()
    pk = uuid5(NAMESPACE_URL, f"allmanager.gateway6:{company_id}:{kind}:{stable_key}")
    row, created = GatewayEvent.objects.get_or_create(
        pk=pk, company_id=company_id,
        defaults={"kind":kind, "source_key":stable_key, "object_id":object_id,
                  "correlation_id":correlation_id or corr or conversation_id or object_id,
                  "conversation_id":conversation_id, "occurred_at":occurred_at or timezone.now()},
    )
    if row.object_id != object_id:
        raise ValueError("Gateway event key must identify one object")
    if created and schedule:
        enqueue(company_id, "gateway6.event", f"gateway6:event:{pk}", {"event_id": str(pk)})
    return row


@handler("gateway6.event")
def persist_delivery(job):
    event = job.payload.get("event_id")
    if not event:
        return Outcome.blocked("event_missing")
    qs = GatewayEvent.objects.filter(company_id=job.company_id, pk=event)
    if not qs.exists():
        return Outcome.blocked("event_missing")
    qs.filter(processed_at=None).update(processed_at=timezone.now())
    return Outcome.saved("internal_event_processed")


def domain_emit(company_id, kind, object_id, **kwargs):
    """Signals and legacy writes do not change or widen the current DB scope."""
    if connection.in_atomic_block and bound(company_id):
        return emit(company_id, kind, object_id, **kwargs)
    return None


from django.db.models.signals import post_save  # noqa: E402
from django.dispatch import receiver  # noqa: E402
from core import models as m  # noqa: E402


@receiver(post_save, sender=m.Conversation)
@receiver(post_save, sender=m.Message)
@receiver(post_save, sender=m.LeadEvent)
@receiver(post_save, sender=m.Notification)
@receiver(post_save, sender=m.AssistantConfigurationVersion)
@receiver(post_save, sender=m.ClinicEvent)
def persisted_event(sender, instance, created, raw=False, **kwargs):
    if raw or not created or not connection.in_atomic_block or not bound(instance.company_id):
        return
    c, pk = instance.company_id, instance.pk
    if sender is m.Conversation:
        emit(c, "conversation.started", pk, key=pk, conversation_id=pk, occurred_at=instance.created_at)
    elif sender is m.Message and instance.direction == "in":
        emit(c, "message.received", pk, key=pk, conversation_id=instance.conversation_id,
             occurred_at=instance.created_at)
    elif sender is m.LeadEvent:
        kind = "lead.created" if instance.action == "created" else "lead.updated"
        if instance.action != "created" and instance.action not in ("field", "status", "comment", "file"):
            return
        lead = m.Lead.objects.filter(company_id=c, pk=instance.lead_id).only("source","source_id").first()
        fallback = lead.source_id if lead and lead.source in ("call","chat") and not chain()[0] else None
        conv = fallback if lead and lead.source=="chat" and m.Conversation.objects.filter(company_id=c,pk=fallback).exists() else None
        emit(c, kind, instance.lead_id, key=pk, correlation_id=fallback if lead and (conv or lead.source=="call") else None,
             conversation_id=conv, occurred_at=instance.created_at)
    elif sender is m.Notification:
        emit(c, "notification.sent", pk, key=pk, occurred_at=instance.created_at)
    elif sender is m.ClinicEvent:
        if (instance.kind in ("ticket.opened","ticket.release","ticket.move") and instance.ticket_id
                and instance.ticket.state=="open"):
            emit(c,"slot.released",instance.ticket_id,key=pk,occurred_at=instance.occurred_at)
    elif sender is m.AssistantConfigurationVersion:
        emit(c, "assistant.config_updated", pk, key=pk, occurred_at=instance.created_at)


def call_lifecycle(call, *, connected=False, finished=False, missed=False, transferred=False,
                   started=False, occurred_at=None, transfer_key=None):
    if call.type == "gateway_test":
        return
    for present, kind in ((started,"call.started"), (connected,"call.answered"), (finished,"call.ended"),
                          (missed,"call.missed"), (transferred,"call.transferred")):
        if present:
            domain_emit(call.company_id, kind, call.pk,
                        key=transfer_key if kind=="call.transferred" and transfer_key else call.pk,
                        correlation_id=call.pk, conversation_id=call.conversation_id, occurred_at=occurred_at)


def latest_events(company_id, *, limit=25):
    """Safe after the already authorized company scope. No payload, provider ref or raw error."""
    if not bound(company_id):
        return []
    rows = list(GatewayEvent.objects.filter(company_id=company_id).order_by("-occurred_at","-id")[:min(50,max(1,limit))])
    from core.communications.models_delivery import DeliveryJob
    jobs = {item.idempotency_key: item for item in DeliveryJob.objects.filter(
         company_id=company_id,kind="gateway6.event",idempotency_key__in=[f"gateway6:event:{x.pk}" for x in rows]
         ).only("idempotency_key","status","attempts","result_code")}
    result = []
    for row in rows:
        job = jobs.get(f"gateway6:event:{row.pk}")
        result.append(dict(id=row.pk, kind=row.kind, objectId=row.object_id, conversationId=row.conversation_id,
                         correlationId=row.correlation_id, schemaVersion=row.schema_version, occurredAt=row.occurred_at,
                         processedAt=row.processed_at, state=job.status if job else "not_scheduled",
                         attempts=job.attempts if job else 0, code=job.result_code if job else ""))
    return result
