"""Durable, consent-aware internal notifications. No external transport enabled here."""
from datetime import datetime, timedelta, timezone as utc

from django.utils import timezone

from .. import models as m
from ..identity_models import AccountProfile
from .delivery import Outcome, enqueue, handler
from .models_delivery import DeliveryJob, NotificationRule


CHANNELS = ("in_app","email","telegram","sms","push")
EVENTS = {
    "lead.new": ("Новая заявка","Новая заявка сохранена в CRM.","/app/leads"),
    "call.new": ("Новый звонок","Запись звонка появилась в журнале.","/app/calls"),
    "call.missed": ("Пропущенный звонок","Проверьте журнал звонков.","/app/calls"),
    "inbox.idle": ("Диалог без активности 10 минут","Откройте назначенный диалог в Inbox.","/app/inbox"),
    "message.new": ("Новое сообщение","Новое входящее сообщение в Inbox.","/app/inbox"),
    "staff.assigned": ("Назначение сотрудника","Вам назначено обращение.",""),
    "appointment.created": ("Создана запись","Проверьте рабочий календарь.","/app/calendar"),
    "appointment.moved": ("Запись перенесена","Время или ресурс изменены в календаре.","/app/calendar"),
    "appointment.cancelled": ("Запись отменена","Запись отменена в календаре.","/app/calendar"),
    "appointment.reminder": ("Напоминание о записи","В календаре скоро запланирована запись.","/app/calendar"),
    "ticket.released": ("Освободился талон","Обновился статус талона или предложения.","/app/clinic"),
    "moderation.status": ("Статус модерации изменился","Откройте мастер настройки и проверьте решение.","/onboarding"),
    "integration.error": ("Ошибка интеграции","Проверьте статус интеграции.","/app/integrations"),
    "limit.warning": ("Приближается лимит","Использовано не менее 80% ресурса. Проверьте тариф и лимиты.","/app/billing"),
    "limit.reached": ("Достигнут лимит","Проверьте ограничения текущего плана.",""),
    "system": ("Системное событие","Проверьте событие компании.",""),
}
EVENT_CHOICES = tuple(EVENTS)
ROLES = ("owner","admin","staff","accountant")


def publish_notification(company_id, event, key, *, entity_id=None, recipient_id=None, not_before=None, activity_at=None):
    if event not in EVENTS:
        raise ValueError("Unknown notification event")
    payload={"event":event,"entity":str(entity_id or ""),"recipient":str(recipient_id or "")}
    from core.gateway6.events import chain
    correlation, conversation = chain()
    if correlation:
        payload["chain"] = str(correlation)
        if conversation:
            payload["conversation"] = str(conversation)
    if activity_at:
        payload["activity"]=activity_at.astimezone(utc.utc).isoformat()
    return enqueue(company_id,"notification.fanout",f"notify:{event}:{key}",payload,not_before=not_before)


def disabled_account(member):
    return AccountProfile.objects.filter(user_id=member.user_id,notifications=False).exists()


def preferences(member,event):
    return m.Preference.objects.filter(company_id=member.company_id,user_id=member.user_id,kind=event).values_list("channels",flat=True).first()


def allowed(member,event,channel):
    if not member or disabled_account(member):
        return False
    selected = preferences(member,event)
    # External channels require explicit recipient opt-in, not an owner's rule alone.
    return channel in (selected if selected is not None else ["in_app"]) or (channel == "in_app" and "app" in (selected or []))


def active_members(company_id):
    return m.Membership.objects.filter(company_id=company_id,disabled_at=None,removed_at=None,user__is_active=True)


def reminder_is_current(job):
    payload = job.payload
    if payload["event"] == "inbox.idle":
        from .models_inbox import InboxThread
        qs=InboxThread.objects.filter(company_id=job.company_id,conversation_id=payload["entity"],
            conversation__state="operator",conversation__assignee_id=payload["recipient"],
            last_activity_at__lte=timezone.now()-timedelta(minutes=10),reminded_at__isnull=False)
        if payload.get("activity"):
            qs=qs.filter(last_activity_at=datetime.fromisoformat(payload["activity"]))
        return qs.exists()
    if payload["event"] == "staff.assigned":
        q={"company_id":job.company_id,"pk":payload["entity"],"assignee_id":payload["recipient"]}
        return m.Lead.objects.filter(**q).exists() or m.Conversation.objects.filter(**q).exists()
    if payload["event"] == "message.new" and payload.get("recipient"):
        return m.Message.objects.filter(company_id=job.company_id,pk=payload["entity"],
            conversation__assignee_id=payload["recipient"]).exists()
    if payload["event"] != "appointment.reminder":
        return True
    row = m.Appointment.objects.filter(company_id=job.company_id,pk=payload["entity"],status__in=("held","booked")).first()
    if not row or row.starts_at <= timezone.now():
        return False
    return row.starts_at == datetime.fromisoformat(payload["start"]) if "start" in payload else timezone.now() >= row.starts_at - timedelta(hours=1)


def appointment_reminder(company_id, appointment):
    # Scope dedupe by scheduled instant; moving/cancelling invalidates the
    # former queued reminder without mutating prior delivery history.
    starts = appointment.starts_at.astimezone(utc.utc).isoformat()
    key = f"notify:appointment.reminder:{appointment.pk}:{starts}"
    return enqueue(company_id,"notification.fanout",key,
        {"event":"appointment.reminder","entity":str(appointment.pk),"recipient":"","start":starts},
        not_before=max(timezone.now(),appointment.starts_at-timedelta(hours=1)))


@handler("notification.fanout")
def fanout(job):
    event, assigned = job.payload["event"],job.payload.get("recipient")
    if not reminder_is_current(job):
        return Outcome.suppressed("event_context_no_longer_current")
    rule = NotificationRule.objects.filter(company_id=job.company_id,event=event).first()
    if rule and not rule.enabled:
        return Outcome.suppressed("notification_rule_disabled")
    channels = rule.channels if rule else ["in_app"]
    members = active_members(job.company_id)
    if assigned:
        # Targeted assignments must never be expanded to a broad role rule.
        members = members.filter(user_id=assigned)
        if rule:
            # Explicit opt-in to assignment rule audience still applies.
            from django.db.models import Q
            members = members.filter(Q(role__in=rule.roles) | Q(user_id__in=rule.recipient_ids))
    elif rule:
        from django.db.models import Q
        members = members.filter(Q(role__in=rule.roles) | Q(user_id__in=rule.recipient_ids))
    else:
        members = members.filter(role__in=("owner","admin"))
    dispatched = 0
    for member in members:
        for channel in channels:
            if allowed(member,event,channel):
                enqueue(job.company_id,"notification.send",f"notify:dispatch:{job.pk}:{member.user_id}:{channel}",
                        {"event":event,"recipient":str(member.user_id),"channel":channel,"source":str(job.pk),
                         **{name:job.payload[name] for name in ("chain","conversation") if name in job.payload}})
                dispatched += 1
    return Outcome.saved("fanout_saved") if dispatched else Outcome.suppressed("no_consented_recipients")


@handler("notification.send")
def deliver_notification(job):
    event, channel = job.payload["event"],job.payload["channel"]
    member = active_members(job.company_id).filter(user_id=job.payload["recipient"]).first()
    source = DeliveryJob.objects.filter(company_id=job.company_id,pk=job.payload["source"],kind="notification.fanout").first()
    if not source or not reminder_is_current(source):
        return Outcome.suppressed("event_context_no_longer_current")
    if not allowed(member,event,channel):
        return Outcome.suppressed("recipient_opted_out_or_access_revoked")
    rule = NotificationRule.objects.filter(company_id=job.company_id,event=event).first()
    if rule and (not rule.enabled or channel not in rule.channels):
        return Outcome.suppressed("notification_rule_disabled")
    if channel != "in_app":
        # Intentionally never call any external adapter until provider access,
        # delivery receipts and a scoped allowlist are approved.
        return Outcome.blocked("external_notification_provider_unconfigured")
    title, body, href = EVENTS[event]
    if rule:
        title, body = rule.title,rule.body
    from core.gateway6.events import event_context
    with event_context(job.payload.get("chain") or job.pk, job.payload.get("conversation")):
        note=m.Notification.objects.create(company_id=job.company_id,user_id=member.user_id,
            kind=event,title=title,body=body,href=href)
    return Outcome.saved("in_app_saved",str(note.pk))
