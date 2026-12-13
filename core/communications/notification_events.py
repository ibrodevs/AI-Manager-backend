"""Persist notification intents at domain writes; payloads only carry row IDs."""
import hashlib

from django.db import connection, transaction
from django.db.models.signals import post_save, pre_save
from django.dispatch import receiver
from django.utils import timezone as clock

from .. import models as m
from .notifications import appointment_reminder, publish_notification


OBSERVED = (m.Lead,m.Call,m.Message,m.Conversation,m.Appointment,m.ClinicEvent,m.Moderation,m.Integration,m.Company)
WATCH = {m.Call:("state","outcome","end_reason","connected_at","ended_at"),m.Lead:("assignee_id",),
         m.Conversation:("assignee_id",),m.Appointment:("starts_at","ends_at","resource_id","status"),
         m.Moderation:("status",),m.Integration:("status","errors24h"),m.Company:("status",)}


def event_scope(company_id):
    """Signals consume, never create or broaden, an authorized tenant scope.

    Service-only scopes and privileged maintenance may persist the source
    without a tenant context: their explicitly authorized action/worker may
    emit later under the domain-established tenant.
    """
    if connection.vendor != "postgresql":
        return True
    if not connection.in_atomic_block:
        return False
    with connection.cursor() as cursor:
        cursor.execute("SELECT NULLIF(current_setting('app.company_id', true), '')")
        return cursor.fetchone()[0] == str(company_id)


@receiver(pre_save)
def remember_notification_state(sender,instance,raw=False,**_):
    if raw or sender not in WATCH or instance._state.adding:
        return
    company_id = instance.pk if sender is m.Company else instance.company_id
    if not event_scope(company_id):
        return
    own = {"company_id":company_id} if sender is not m.Company else {}
    instance._prior_notification_state = (sender.objects.filter(pk=instance.pk,**own)
                                          .values(*WATCH[sender]).first() or {})


def digest_change(value):
    return hashlib.sha256(str(value).encode()).hexdigest()[:24]


@receiver(post_save)
def enqueue_domain_notification(sender,instance,created,raw=False,**_):
    if raw or sender not in OBSERVED:
        return
    c,i = (instance.pk if sender is m.Company else instance.company_id),instance.pk
    if not event_scope(c):
        return
    old = getattr(instance,"_prior_notification_state",{})
    at = clock.now()
    def send(event,key,recipient=None):
        publish_notification(c,event,key,entity_id=i,recipient_id=recipient)
    def changed(field):
        return field in old and getattr(instance,field) != old[field]
    def change_key(label, payload):
        # Applied writes changing the same value at another time are distinct,
        # while no-op model saves don't emit events.
        return f"{label}:{i}:{digest_change((payload, at.isoformat()))}"
    with transaction.atomic():
        if sender is m.Lead:
            if created: send("lead.new",f"lead:{i}:new")
            if instance.assignee_id and (created or changed("assignee_id")):
                send("staff.assigned",change_key("lead",instance.assignee_id),instance.assignee_id)
        elif sender is m.Call:
            if instance.type == "gateway_test":
                return
            if created: send("call.new",f"call:{i}:new")
            missed = (instance.outcome in ("missed","no_answer") or
                (instance.state in ("ended","failed") and not instance.connected_at and
                 instance.end_reason in ("no_answer","timeout","rejected","missed","busy","cancelled","gateway_lost")))
            if missed: send("call.missed",f"call:{i}:missed")
            from core.gateway6.events import call_lifecycle
            call_lifecycle(instance, started=created, connected=bool(instance.connected_at) and (created or changed("connected_at")),
                           finished=instance.state in ("ended","failed") and (created or changed("state")),
                           missed=missed and (created or changed("state")), occurred_at=at)
        elif sender is m.Message and created and instance.direction == "in":
            send("message.new",f"message:{i}:new",instance.conversation.assignee_id)
        elif sender is m.Conversation and instance.assignee_id and (created or changed("assignee_id")):
            send("staff.assigned",change_key("conversation",instance.assignee_id),instance.assignee_id)
        elif sender is m.Appointment:
            active = instance.status in ("booked","held")
            moved = any(changed(x) for x in ("starts_at","ends_at","resource_id"))
            if active and (created or moved or changed("status")):
                appointment_reminder(c,instance)
            if created and active: send("appointment.created",f"appointment:{i}:created")
            if moved and active: send("appointment.moved",change_key("appointment",instance.starts_at))
            if changed("status") and instance.status == "cancelled":
                send("appointment.cancelled",change_key("appointment",instance.status))
        elif sender is m.ClinicEvent and created and instance.kind in ("ticket.opened","ticket.cancel","ticket.reserve_expired","waitlist.offer"):
            send("ticket.released",f"clinic:{i}:released")
        elif sender is m.Moderation and (created or changed("status")):
            send("moderation.status",change_key("moderation",instance.status))
        elif sender is m.Company and changed("status") and instance.status not in ("closed",):
            send("system",change_key("workspace_status",instance.status))
        elif sender is m.Integration and instance.status in ("error","degraded") and (created or changed("status") or changed("errors24h")):
            key = change_key("integration",instance.status)
            send("integration.error",key)
            from core.gateway6.events import domain_emit
            domain_emit(c, "integration.failed", i, key=key, occurred_at=at)
