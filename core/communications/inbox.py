"""Canonical Inbox used by authenticated staff, the widget and official providers."""
from datetime import timedelta
import hashlib
from pathlib import PurePath
import uuid

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from django.utils.http import content_disposition_header
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from .. import models as m
from .. import services as svc
from ..images import MAX_IMAGE_BYTES, normalize_image
from ..middleware import set_tenant
from .delivery import enqueue, record_receipt
from .models_delivery import DeliveryJob
from .models_inbox import InboxAction, InboxFile, InboxMessage, InboxRead, InboxThread

CHANNELS = ("widget", "telegram", "whatsapp", "instagram", "facebook", "vk", "phone")
PUBLIC_STATUS = {"saved":"saved_local", "processing":"queued", "suppressed":"blocked"}
IDLE_AFTER = timedelta(minutes=10)


class Conflict(APIException):
    status_code = 409
    default_code = "conflict"


def norm_id(value, *, limit=200):
    value = str(value)
    if not 1 <= len(value) <= limit or not value.strip() or any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise ValidationError("Идентификатор события или канала некорректен.")
    return value


def key(*parts):
    return hashlib.sha256("\x00".join(str(x) for x in parts).encode()).hexdigest()


def active_company(company_id, *, lock=False):
    set_tenant(company_id)
    q = m.Company.objects.filter(pk=company_id, archived_at__isnull=True).exclude(status__in=("closed","suspended"))
    if lock:
        q = q.select_for_update()
    obj = q.first()
    if obj is None:
        raise NotFound("Компания недоступна.")
    return obj


def member_record(company_id, user_id):
    return m.Membership.objects.filter(company_id=company_id, user_id=user_id, disabled_at__isnull=True,
                                      removed_at__isnull=True,user__is_active=True,role__in=("owner","admin","staff")).first()


@transaction.atomic
def start_thread(company_id, channel, external_thread_id):
    active_company(company_id, lock=True)
    from ..platform5.plans_guard import ensure_capability, ensure_limit
    entitlement=ensure_capability(company_id,"features","widget" if channel=="widget" else "inbox",lock=False)
    if entitlement:
        ensure_capability(company_id,"channels",channel,lock=False)
    ident = norm_id(external_thread_id)
    if channel not in CHANNELS:
        raise ValidationError("Неизвестный канал.")
    row = InboxThread.objects.filter(company_id=company_id, channel=channel, thread_key=ident).select_related("conversation").first()
    if row:
        return row.conversation
    conv = m.Conversation.objects.filter(company_id=company_id, channel=channel, external_id=ident).order_by("-created_at").first()
    if conv is None:
        if entitlement:
            ensure_limit(company_id,"dialogs",lock=False,access=entitlement)
        conv = m.Conversation.objects.create(company_id=company_id, channel=channel, external_id=ident, needs_human=True)
    InboxThread.objects.create(company_id=company_id, conversation=conv, channel=channel, thread_key=ident,
                              last_activity_at=conv.last_message_at)
    return conv


def thread_for(conv):
    row = InboxThread.objects.filter(company_id=conv.company_id, conversation=conv).first()
    if row:
        return row
    # Older rows may reuse external_id. Their staff history must remain
    # readable, but only a configured bound thread can transport a reply.
    return InboxThread.objects.create(company_id=conv.company_id, conversation=conv, channel=conv.channel,
                                      thread_key=f"legacy:{conv.pk}", last_activity_at=conv.last_message_at)


def safe_file(upload):
    if isinstance(upload, dict):
        content = upload.get("content")
        if not isinstance(content, bytes) or not 0 < len(content) <= MAX_IMAGE_BYTES:
            raise ValidationError("Файл должен быть не более 1 МБ.")
        upload = SimpleUploadedFile(str(upload.get("name") or "attachment"), content,
                                    content_type=upload.get("media_type") or "application/octet-stream")
    if not 0 < getattr(upload, "size", 0) <= MAX_IMAGE_BYTES:
        raise ValidationError("Файл должен быть не более 1 МБ.")
    mime = upload.content_type
    if mime in ("image/png", "image/jpeg"):
        content, mime, ext = normalize_image(upload), "image/png", ".png"
    elif mime == "text/plain":
        try:
            content = upload.read(MAX_IMAGE_BYTES + 1)
            if not 0 < len(content) <= MAX_IMAGE_BYTES or "\x00" in content.decode("utf-8"):
                raise ValueError()
        except (UnicodeError, ValueError) as exc:
            raise ValidationError("Ожидается обычный UTF-8 текст.") from exc
        ext = ".txt"
    else:
        raise ValidationError("Допустимы изображения PNG/JPEG и UTF-8 TXT.")
    stem = PurePath(upload.name).stem.strip(" .")
    stem = "".join(c for c in stem if c.isalnum() or c in " ._-")[:140] or "attachment"
    return {"name":stem+ext,"media_type":mime,"content":content,"size":len(content)}


def clean_message(body, attachments):
    if not isinstance(body, str) or len(body) > 4000 or "\x00" in body:
        raise ValidationError("Текст сообщения должен быть не более 4000 символов.")
    body = body.strip()
    if len(attachments) > 4:
        raise ValidationError("Добавьте не более четырёх вложений за раз.")
    files = [safe_file(value) for value in attachments]
    if sum(x["size"] for x in files) > 2*MAX_IMAGE_BYTES:
        raise ValidationError("Общий размер вложений не должен превышать 2 МБ.")
    if not (body or files):
        raise ValidationError("Введите сообщение или добавьте файл.")
    return body, files


def fingerprint(body, files):
    return key(body,*[(f["name"], f["media_type"], hashlib.sha256(f["content"]).hexdigest()) for f in files])


def create_message(conv, *, token, body, files, direction, author, actor=None):
    message = m.Message.objects.create(company_id=conv.company_id, conversation=conv, direction=direction, author=author,
        author_id=str(actor.pk) if actor else "", body=body, status="received" if direction=="in" else "saved_local",
        external_id=f"inbox:{token}")
    meta = InboxMessage.objects.create(company_id=conv.company_id, message=message, key=token,
                                      fingerprint=fingerprint(body,files))
    InboxFile.objects.bulk_create([InboxFile(company_id=conv.company_id,message=message,**f) for f in files])
    return message, meta


def touch(thread, at):
    thread.last_activity_at=at
    thread.reminded_at=None
    thread.save(update_fields=["last_activity_at","reminded_at","opted_out_at"])


def log_action(conv, kind, *, actor=None, previous=None):
    previous = previous or (conv.state,conv.assignee_id)
    event = InboxAction.objects.create(company_id=conv.company_id, conversation=conv, actor=actor, kind=kind,
        previous_state=previous[0], next_state=conv.state,
        previous_assignee=str(previous[1] or ""), next_assignee=str(conv.assignee_id or ""))
    if kind in ("close", "take", "transfer", "assign"):
        from core.gateway6.events import domain_emit
        domain_emit(conv.company_id, "conversation.ended" if kind=="close" else "conversation.handover",
                    conv.pk, key=event.pk, conversation_id=conv.pk, occurred_at=event.created_at)
    return event


@transaction.atomic
def ingest(company_id, channel, external_thread_id, event_id, body="", *, contact_id=None, attachments=()):
    """Trusted normalized adapter input, only after authenticating the transport."""
    conv = start_thread(company_id, channel, external_thread_id)
    conv = m.Conversation.objects.select_for_update().get(company_id=company_id, pk=conv.pk)
    token = key("in", channel, norm_id(event_id))
    body, files = clean_message(body, attachments)
    digest = fingerprint(body, files)
    previous = InboxMessage.objects.select_related("message").filter(company_id=company_id,key=token).first()
    if previous:
        if previous.message.conversation_id != conv.pk or previous.fingerprint != digest:
            raise Conflict("Идентификатор входящего события уже используется.")
        return conv, previous.message, False
    before=(conv.state,conv.assignee_id)
    if contact_id:
        contact=m.Contact.objects.filter(company_id=company_id,pk=contact_id).first()
        if contact is None:
            raise NotFound("Контакт не найден.")
        from ..business_crm import canonical_contact
        conv.contact=canonical_contact(conv.company,contact)
    if conv.state=="closed":
        conv.state="operator" if conv.assignee_id and member_record(company_id,conv.assignee_id) else "ai"
    if conv.assignee_id and not member_record(company_id,conv.assignee_id):
        conv.assignee_id=None
        conv.state="ai"
    thread=thread_for(conv)
    if body.casefold().strip(" .!") in ("стоп","stop"):
        thread.opted_out_at=timezone.now()
    msg,_=create_message(conv,token=token,body=body,files=files,direction="in",author="client")
    conv.window_expires_at=msg.created_at+timedelta(hours=24)
    conv.last_message=body or "Вложение"
    conv.last_message_at=msg.created_at
    conv.unread+=1
    conv.needs_human=conv.state!="operator"
    conv.save()
    touch(thread,msg.created_at)
    if before!=(conv.state,conv.assignee_id):
        log_action(conv,"incoming_reopen",previous=before)
    return conv,msg,True


def delivery_status(msg, meta=None, status=None):
    if msg.direction=="in":
        return "received"
    if meta and meta.visitor_ack_at:
        return "delivered"
    if status:
        if msg.conversation.channel=="widget" and status!="delivered":
            return "saved_local"
        return PUBLIC_STATUS.get(status,status)
    return "saved_local"


def status_of(msg):
    meta=None
    status=None
    if msg.direction!="in":
        meta=InboxMessage.objects.filter(company_id=msg.company_id,message=msg).first()
        if meta and meta.delivery_job_id:
            status=DeliveryJob.objects.filter(company_id=msg.company_id,pk=meta.delivery_job_id).values_list("status",flat=True).first()
    return delivery_status(msg,meta,status)


def file_json(item):
    return dict(id=str(item.pk),name=item.name,mediaType=item.media_type,size=item.size)


def messages_json(company_id, messages):
    # One bulk read of metadata, receipts and file names for each poll; never
    # fetch attachment bytes when only rendering the transcript.
    from collections import defaultdict

    if not messages:
        return []
    metas={row.message_id:row for row in InboxMessage.objects.filter(company_id=company_id,
        message_id__in=[msg.pk for msg in messages if msg.direction=="out"])}
    jobs=dict(DeliveryJob.objects.filter(company_id=company_id,pk__in=[x.delivery_job_id for x in metas.values()
        if x.delivery_job_id]).values_list("pk","status"))
    files=defaultdict(list)
    for f in InboxFile.objects.filter(company_id=company_id,message_id__in=[x.pk for x in messages]).defer("content").order_by("created_at","pk"):
        files[f.message_id].append(file_json(f))
    result=[]
    for msg in messages:
        meta=metas.get(msg.pk)
        result.append(dict(id=str(msg.pk),direction=msg.direction,author=msg.author,body=msg.body,
            status=delivery_status(msg,meta,jobs.get(meta.delivery_job_id) if meta else None),
            createdAt=msg.created_at,attachments=files[msg.pk]))
    return result


def message_json(msg):
    return messages_json(msg.company_id,[msg])[0]


def visitor_messages(company_id, conversation_id):
    if not InboxThread.objects.filter(company_id=company_id,conversation_id=conversation_id,channel="widget",
            conversation__company_id=company_id,conversation__channel="widget").exists():
        raise NotFound()
    return m.Message.objects.filter(company_id=company_id,conversation_id=conversation_id,
        inbox_meta__company_id=company_id).filter(Q(direction="in",author="client")|Q(direction="out",author="operator"))


@transaction.atomic
def widget_transcript(company_id, conversation_id, *, after=None, limit=50):
    active_company(company_id)
    q=visitor_messages(company_id,conversation_id)
    if after:
        cursor=q.filter(pk=after).first()
        if not cursor:
            raise NotFound("Курсор диалога не найден.")
        q=q.filter(Q(created_at__gt=cursor.created_at)|Q(created_at=cursor.created_at,pk__gt=cursor.pk))
    messages=list(q.select_related("conversation").order_by("created_at","pk")[:max(1,min(int(limit),100))])
    return {"messages":messages_json(company_id,messages),"next":str(messages[-1].pk) if messages else None}


@transaction.atomic
def widget_ack(company_id, conversation_id, message_ids):
    active_company(company_id)
    q=visitor_messages(company_id,conversation_id).filter(direction="out",author="operator")
    if len(message_ids)>100:
        raise ValidationError("Подтвердите не более 100 сообщений.")
    ids=[uuid.UUID(str(value)) for value in message_ids]
    rows=InboxMessage.objects.select_for_update().filter(company_id=company_id,message__in=q.filter(pk__in=ids),visitor_ack_at__isnull=True)
    count=0
    for row in rows:
        if not row.delivery_job_id:
            continue
        receipt=record_receipt(company_id,row.delivery_job_id,"delivered",
            provider_ref=f"widget:{conversation_id}:{row.message_id}",detail="widget_render_confirmed")
        if not receipt or receipt.status!="delivered":
            continue
        row.visitor_ack_at=timezone.now()
        row.save(update_fields=["visitor_ack_at"])
        count+=1
    return count


@transaction.atomic
def widget_file(company_id, conversation_id, file_id):
    active_company(company_id)
    q=visitor_messages(company_id,conversation_id)
    f=InboxFile.objects.filter(company_id=company_id,message__in=q,pk=file_id).first()
    if f is None:
        raise NotFound()
    return f


def attachment_response(f):
    return HttpResponse(bytes(f.content),content_type="application/octet-stream",headers={
        "Content-Disposition":content_disposition_header(True,f.name),"Cache-Control":"private, no-store",
        "Cross-Origin-Resource-Policy":"same-origin","X-Content-Type-Options":"nosniff",
        "Content-Security-Policy":"default-src 'none'; sandbox",
    })


def customer_opted_out(conv, binding=None):
    if binding and binding.opted_out_at:
        return True
    scope=Q(conversation=conv)
    if conv.contact_id:
        scope|=Q(conversation__company_id=conv.company_id,conversation__contact_id=conv.contact_id)
    return InboxThread.objects.filter(company_id=conv.company_id,opted_out_at__isnull=False).filter(scope).exists()


def cancel_automatic_drafts(conv):
    # A manual takeover must never leave an AI draft eligible for automatic
    # approval, history delivery or an old client path. Human messages remain.
    m.Message.objects.filter(company_id=conv.company_id,conversation=conv,direction="out",author="ai",status="draft").delete()


def staff_reply(c, conv, candidate, body="", uploads=(), *, require_transport=False):
    if conv.state=="closed":
        raise Conflict("Сначала откройте диалог.")
    if conv.assignee_id and conv.assignee_id!=c.user.pk:
        raise PermissionDenied("Перед ответом назначьте диалог себе.")
    thread=thread_for(conv)
    if customer_opted_out(conv,thread):
        raise PermissionDenied("Клиент отказался от исходящих сообщений.")
    body, files=clean_message(body,uploads)
    token=key("out",conv.pk,c.user.pk,norm_id(candidate,limit=80))
    previous=InboxMessage.objects.select_related("message").filter(company_id=conv.company_id,key=token).first()
    if previous:
        if previous.fingerprint!=fingerprint(body,files):
            raise Conflict("Эта отправка уже сохранена с другим содержимым.")
        return previous.message,False
    from ..platform5.plans_guard import ensure_capability
    ensure_capability(conv.company_id,"features","inbox")
    ensure_capability(conv.company_id,"channels",conv.channel,lock=False)
    before=(conv.state,conv.assignee_id)
    conv.assignee=c.user
    conv.state="operator"
    conv.needs_human=False
    kind=None
    if conv.channel=="widget" and not thread.thread_key.startswith("legacy:"):
        kind="inbox.widget_reply"
    elif conv.channel!="widget":
        from .channels import channel_send_enabled
        if channel_send_enabled(conv.company_id,conv.channel):
            if conv.channel in ("whatsapp","instagram","facebook") and (
                not conv.window_expires_at or conv.window_expires_at<=timezone.now()
            ):
                raise Conflict("Окно ручного ответа закрыто. Одобренные шаблоны не подключены.")
            kind="inbox.provider_reply"
        elif require_transport:
            # The old send command promised transmission, not local save.
            # Keep its 400 and no record when no real provider is configured.
            raise ValidationError("Отправка недоступна: провайдер канала не настроен.")
    msg,meta=create_message(conv,token=token,body=body,files=files,direction="out",author="operator",actor=c.user)
    cancel_automatic_drafts(conv)
    if kind:
        job=enqueue(conv.company_id,kind,f"inbox:reply:{msg.pk}",{"message_id":str(msg.pk)})
        meta.delivery_job_id=job.pk
        meta.save(update_fields=["delivery_job_id"])
    conv.last_message=body or "Вложение"
    conv.last_message_at=msg.created_at
    conv.unread=0
    conv.save()
    InboxRead.objects.update_or_create(company_id=conv.company_id,conversation=conv,user=c.user,defaults={"read_at":msg.created_at})
    touch(thread,msg.created_at)
    if before!=(conv.state,conv.assignee_id):
        log_action(conv,"take",actor=c.user,previous=before)
    return msg,True


def change_conversation(c, conv, action, *, assignee_id=None):
    previous=(conv.state,conv.assignee_id)
    if action in ("take","assign","transfer"):
        if conv.state=="closed":
            raise Conflict("Сначала откройте диалог.")
        if action=="take":
            assignee_id=c.user.pk
        if not assignee_id or not member_record(conv.company_id,assignee_id):
            raise NotFound("Сотрудник недоступен.")
        if action=="transfer" and conv.assignee_id!=c.user.pk and c.member.role=="staff":
            raise PermissionDenied("Можно передать только свой диалог.")
        conv.assignee_id=assignee_id
        conv.state="operator"
        conv.needs_human=False
        cancel_automatic_drafts(conv)
    elif action=="release":
        if conv.state!="operator":
            raise Conflict("Диалог не находится у оператора.")
        # Stage 4 returns to the waiting queue, not a synthetic AI responder.
        conv.assignee_id=None
        conv.state="ai"
        conv.needs_human=True
    elif action=="close":
        conv.state="closed"
        conv.needs_human=False
    elif action=="reopen":
        if conv.state!="closed":
            raise Conflict("Диалог уже открыт.")
        conv.state="operator" if conv.assignee_id and member_record(conv.company_id,conv.assignee_id) else "ai"
        conv.needs_human=conv.state!="operator"
    if previous!=(conv.state,conv.assignee_id):
        conv.save(update_fields=["state","assignee","needs_human"])
        touch(thread_for(conv),timezone.now())
        log_action(conv,action,actor=c.user,previous=previous)
        svc.audit(c,"inbox."+action,conv.pk,before={"state":previous[0],"assigneeId":str(previous[1] or "")},
                  after={"state":conv.state,"assigneeId":str(conv.assignee_id or "")})
    return conv


def lead_from_conversation(c, conv, title):
    thread=thread_for(conv)
    existing=m.Lead.objects.filter(company_id=conv.company_id,source="chat",source_id=conv.pk).order_by("created_at").first()
    if existing:
        if not svc.rows(c,m.Lead).filter(pk=existing.pk).exists():
            raise NotFound("Заявка недоступна.")
        return existing,False
    if conv.assignee_id and conv.assignee_id!=c.user.pk and c.member.role=="staff":
        raise PermissionDenied("Недостаточно прав.")
    lead=svc.new_lead(c,dict(title=title,type="other",contactId=str(conv.contact_id) if conv.contact_id else None,
                            channel=conv.channel),source="chat",source_id=conv.pk,staff_manual=True,staff_chat=True)
    thread.lead=lead
    thread.save(update_fields=["lead"])
    log_action(conv,"lead_created",actor=c.user)
    return lead,True


@transaction.atomic
def remind_idle(company_id, *, at=None, limit=100):
    """Worker tick: one private in-app reminder per operator activity window."""
    active_company(company_id)
    at=at or timezone.now()
    cutoff=at-IDLE_AFTER
    ids=InboxThread.objects.filter(company_id=company_id,last_activity_at__lte=cutoff,reminded_at__isnull=True,
        conversation__state="operator",conversation__assignee__isnull=False).order_by("last_activity_at").values_list("conversation_id",flat=True)[:limit]
    count=0
    for cid in list(ids):
        conv=m.Conversation.objects.select_for_update().filter(company_id=company_id,pk=cid,state="operator").first()
        if not conv:
            continue
        thread=InboxThread.objects.select_for_update().filter(company_id=company_id,conversation_id=cid,
            last_activity_at__lte=cutoff,reminded_at__isnull=True).first()
        if not thread or not conv.assignee_id or not member_record(company_id,conv.assignee_id):
            continue
        from .notifications import publish_notification
        publish_notification(company_id,"inbox.idle",f"{thread.pk}:{thread.last_activity_at.isoformat()}",
                             entity_id=conv.pk,recipient_id=conv.assignee_id,activity_at=thread.last_activity_at)
        thread.reminded_at=at
        thread.save(update_fields=["reminded_at"])
        log_action(conv,"idle_reminder")
        count+=1
    return count
