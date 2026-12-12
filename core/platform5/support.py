"""Ticket-only support. Internal roles never enter a customer's session."""
from datetime import timedelta
import hashlib
from pathlib import PurePath
import uuid
from urllib.parse import unquote

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import DatabaseError, connection, transaction
from django.db.models import Q
from django.http import HttpResponse
from django.utils import timezone
from django.utils.http import content_disposition_header
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import models as m
from ..api import context
from ..images import MAX_IMAGE_BYTES, normalize_image
from ..organization import StrictSerializer, prepare
from ..pagination import CorePagination
from ..platform_access import PREFIX
from ..services import audit
from .support_models import CATEGORIES, PRIORITIES, STATUSES, SupportFile, SupportHistory, SupportIndex, SupportReply, SupportTicket

CAP="support.tickets"
CONSENT_VERSION="ticket-sharing-v1"
FORMATS=(JSONParser,FormParser,MultiPartParser)
PAGE_PARAMETERS=[OpenApiParameter("search",str),OpenApiParameter("status",str),OpenApiParameter("category",str),
                 OpenApiParameter("priority",str),OpenApiParameter("offset",int),OpenApiParameter("limit",int)]
REASON=OpenApiParameter("X-Support-Reason",str,location=OpenApiParameter.HEADER,required=True,
                        description="Purpose of opening this specific consented ticket; do not enter passwords or customer records.")
PRIVATE={"Cache-Control":"private, no-store"}


class Conflict(APIException):
    status_code=409
    default_code="support_conflict"


@extend_schema_field({"type":"string","description":"Приоритет обращения: low, normal, high или urgent."})
class SupportPriorityField(serializers.ChoiceField):
    def __init__(self,**kwargs):
        super().__init__(choices=PRIORITIES,**kwargs)


class SupportTicketInput(StrictSerializer):
    requestId=serializers.UUIDField()
    subject=serializers.CharField(max_length=160)
    category=serializers.ChoiceField(choices=CATEGORIES)
    priority=SupportPriorityField(default="normal")
    body=serializers.CharField(max_length=4000,allow_blank=True,default="")
    consentToTicketSharing=serializers.BooleanField()
    files=serializers.ListField(child=serializers.FileField(),required=False)


class SupportReplyInput(StrictSerializer):
    requestId=serializers.UUIDField()
    body=serializers.CharField(max_length=4000,allow_blank=True,default="")
    files=serializers.ListField(child=serializers.FileField(),required=False)


class SupportClientActionInput(StrictSerializer):
    action=serializers.ChoiceField(choices=("close","reopen"))


class SupportActionInput(StrictSerializer):
    action=serializers.ChoiceField(choices=("assign","close","reopen","priority"))
    specialistId=serializers.IntegerField(min_value=1,max_value=2**63-1,allow_null=True,required=False)
    priority=SupportPriorityField(required=False)


def form_data(request):
    if not hasattr(request.data,"getlist"):
        return request.data
    parsed={k:request.data.get(k) for k in request.data.keys() if k!="files"}
    parsed["files"]=request.FILES.getlist("files")
    return parsed


def tenant_access(request):
    return context(request)


def client_rows(c):
    records=SupportTicket.objects.filter(company=c.company)
    if c.member.role not in ("owner","admin"):
        records=records.filter(requester=c.user)
    return records


def ticket_for(c,pk,*,lock=False):
    q=client_rows(c).filter(pk=pk)
    if lock:
        q=q.select_for_update()
    row=q.first()
    if row is None:
        raise NotFound("Обращение не найдено.")
    return row


def internal(request,pk=None):
    from .access import require_internal

    if pk is None:
        return require_internal(request,"support.queue")
    # Authorize and record the declared purpose before even looking up a
    # tenant locator. Body/contact/file access only inside this ticket context.
    try:
        reason=unquote(request.headers.get("X-Support-Reason",""),errors="strict").strip()
    except UnicodeError:
        reason=""
    actor=require_internal(request,CAP,reason=reason,target_type="support_ticket",target_id=pk,sensitive=True)
    return actor,reason


def internal_ticket(pk,company_key,*,lock=False):
    rows=SupportTicket.objects.filter(pk=pk,company_id=company_key,consent_at__isnull=False,
                                      consent_version=CONSENT_VERSION)
    if lock:
        rows=rows.select_for_update()
    ticket=rows.first()
    if ticket is None:
        raise NotFound("Обращение не найдено.")
    return ticket


def locator(pk):
    item=SupportIndex.objects.filter(ticket_key=pk).first()
    if item is None:
        raise NotFound("Обращение не найдено.")
    return item


def internal_audit(actor,action,ticket,reason,*,metadata=None):
    from .access import audit_internal
    extra={"companyId":str(ticket.company_id),**(metadata or {})}
    audit_internal(actor,action,target_type="support_ticket",target_id=ticket.pk,reason=reason,metadata=extra)


def sync_index(ticket):
    SupportIndex.objects.update_or_create(ticket_key=ticket.pk,defaults={
        "company_key":ticket.company_id,"category":ticket.category,"priority":ticket.priority,"status":ticket.status,
        "has_specialist":ticket.specialist_id is not None,"created_at":ticket.created_at,"touched_at":ticket.touched_at,
    })


def snapshot(ticket):
    return {"status":ticket.status,"priority":ticket.priority,"specialistId":str(ticket.specialist_id) if ticket.specialist_id else None}


def event(ticket,actor,actor_kind,name,*,before=None,extra=None):
    return SupportHistory.objects.create(company_id=ticket.company_id,ticket=ticket,actor=actor,actor_kind=actor_kind,
                                         event=name,previous=before or {},current={**snapshot(ticket),**(extra or {})})


def normalized_files(uploaded):
    if len(uploaded)>3:
        raise ValidationError("Можно добавить не более трёх файлов.")
    parts=[]
    for upload in uploaded:
        if not 0<upload.size<=MAX_IMAGE_BYTES:
            raise ValidationError("Каждый файл должен быть не более 1 МБ.")
        if upload.content_type in ("image/png","image/jpeg"):
            content,media,extension=normalize_image(upload),"image/png",".png"
        elif upload.content_type=="text/plain":
            try:
                content=upload.read(MAX_IMAGE_BYTES+1)
                if not 0<len(content)<=MAX_IMAGE_BYTES or "\x00" in content.decode("utf-8"):
                    raise ValueError()
            except (UnicodeError,ValueError) as exc:
                raise ValidationError("Для текстовых вложений используйте UTF-8.") from exc
            media,extension="text/plain",".txt"
        else:
            raise ValidationError("Поддерживаются PNG, JPEG и UTF-8 TXT.")
        stem=PurePath(upload.name).stem.strip(" .")
        name="".join(ch for ch in stem if ch.isalnum() or ch in " ._-")[:140] or "attachment"
        parts.append({"filename":name+extension,"media_type":media,"size":len(content),"content":content})
    if sum(x["size"] for x in parts)>MAX_IMAGE_BYTES+MAX_IMAGE_BYTES//2:
        raise ValidationError("Общий размер файлов не должен превышать 1,5 МБ.")
    return parts


def payload_fingerprint(text,parts):
    h=hashlib.sha256(text.encode())
    for part in parts:
        h.update(b"\0"+part["filename"].encode()+b"\0"+part["media_type"].encode()+b"\0"+
                hashlib.sha256(part["content"]).digest())
    return h.hexdigest()


def write_reply(ticket,actor,kind,data,*,initial=False):
    body=data.get("body","").strip()
    parts=normalized_files(data.get("files",[]))
    if not (body or parts):
        raise ValidationError("Напишите сообщение или приложите файл.")
    digest=payload_fingerprint(body,parts)
    q=SupportReply.objects.filter(company_id=ticket.company_id,ticket=ticket,idempotency_key=data["requestId"])
    seen=q.first()
    if seen:
        if seen.actor_id!=actor.pk or seen.channel!=kind or seen.fingerprint!=digest:
            raise Conflict("Это сообщение уже было сохранено с другими данными.")
        return seen,False
    if ticket.status=="closed":
        raise Conflict("Сначала откройте обращение заново.")
    before=snapshot(ticket)
    reply=SupportReply.objects.create(company_id=ticket.company_id,ticket=ticket,actor=actor,channel=kind,body=body,
                                      idempotency_key=data["requestId"],fingerprint=digest)
    SupportFile.objects.bulk_create(SupportFile(company_id=ticket.company_id,reply=reply,**f) for f in parts)
    ticket.touched_at=reply.created_at
    if not initial:
        ticket.status="waiting_client" if kind=="support" else "waiting_support"
    if kind=="support":
        if ticket.specialist_id is None:
            ticket.specialist=actor
        if ticket.first_response_at is None:
            ticket.first_response_at=reply.created_at
    ticket.save(update_fields=["touched_at","status","specialist","first_response_at"])
    sync_index(ticket)
    event(ticket,actor,kind,"opened" if initial else "message",before=before,extra={"replyId":str(reply.pk),"files":len(parts)})
    if kind=="support":
        notify_requester(ticket,"support_reply","Поддержка ответила на обращение")
    return reply,True


def notify_requester(ticket,kind,title):
    if not ticket.requester_id or not m.Membership.objects.filter(company_id=ticket.company_id,user_id=ticket.requester_id,
            disabled_at__isnull=True,removed_at__isnull=True,user__is_active=True).exists():
        return
    # Local inbox notification; no provider/mail/SMS is contacted and no
    # message body or subject is copied into notification delivery.
    m.Notification.objects.create(company_id=ticket.company_id,user_id=ticket.requester_id,kind=kind,
                                   title=title,href=f"/app/support?open={ticket.pk}")


def eligible_specialists():
    return get_user_model().objects.filter(is_active=True,is_staff=True).filter(
        Q(is_superuser=True)|Q(groups__name=PREFIX+"support")).distinct()


def operate(ticket,actor,kind,data):
    verb=data["action"]
    before=snapshot(ticket)
    if verb=="assign":
        if "specialistId" not in data:
            raise ValidationError("Укажите специалиста или снимите назначение.")
        if ticket.status=="closed":
            raise Conflict("Сначала откройте обращение заново.")
        uid=data["specialistId"]
        assigned=eligible_specialists().filter(pk=uid).first() if uid else None
        if uid is not None and not assigned:
            raise NotFound("Специалист недоступен.")
        ticket.specialist=assigned
    elif verb=="priority":
        if "priority" not in data:
            raise ValidationError("Выберите приоритет.")
        ticket.priority=data["priority"]
    elif verb=="close" and ticket.status!="closed":
        ticket.status="closed"
        ticket.closed_at=timezone.now()
    elif verb=="reopen" and ticket.status=="closed":
        ticket.status="waiting_support"
        ticket.closed_at=None
    if before!=snapshot(ticket):
        ticket.touched_at=timezone.now()
        ticket.save(update_fields=["status","priority","specialist","closed_at","touched_at"])
        sync_index(ticket)
        event(ticket,actor,kind,verb,before=before)
        if kind=="support" and verb in ("close","reopen"):
            notify_requester(ticket,"support_ticket_state","Статус обращения в поддержку изменился")
    return ticket


def staff_name(user):
    return user.get_full_name().strip() or "Сотрудник поддержки" if user else None


def ticket_json(ticket,*,internal=False):
    data={"id":str(ticket.pk),"subject":ticket.subject,"category":ticket.category,"priority":ticket.priority,
          "state":ticket.status,"specialist":staff_name(ticket.specialist) if ticket.specialist_id else None,
          "createdAt":ticket.created_at,"updatedAt":ticket.touched_at,"firstResponseAt":ticket.first_response_at,
          "closedAt":ticket.closed_at}
    if internal:
        data["companyName"]=str(ticket.company.name)
        data["companyId"]=str(ticket.company_id)
        data["consentAt"]=ticket.consent_at
        data["specialistId"]=str(ticket.specialist_id) if ticket.specialist_id else None
    return data


def index_json(row):
    return {"id":str(row.ticket_key),"category":row.category,"priority":row.priority,"state":row.status,
            "assigned":row.has_specialist,"createdAt":row.created_at,"updatedAt":row.touched_at}


def replies_json(ticket,replies):
    files={}
    for f in SupportFile.objects.filter(company_id=ticket.company_id,reply_id__in=[r.pk for r in replies]).defer("content"):
        files.setdefault(f.reply_id,[]).append({"id":str(f.pk),"filename":f.filename,"mediaType":f.media_type,"size":f.size})
    return [{"id":str(r.pk),"side":r.channel,"body":r.body,"createdAt":r.created_at,"files":files.get(r.pk,[])} for r in replies]


def detail(ticket,request,*,internal=False):
    query=SupportReply.objects.filter(company_id=ticket.company_id,ticket=ticket)
    cursor=request.query_params.get("before")
    if cursor:
        pk=serializers.UUIDField().run_validation(cursor)
        mark=query.filter(pk=pk).first()
        if not mark:
            raise NotFound("Предыдущее сообщение не найдено.")
        query=query.filter(Q(created_at__lt=mark.created_at)|Q(created_at=mark.created_at,pk__lt=mark.pk))
    window=list(query.order_by("-created_at","-pk")[:51])
    replies=list(reversed(window[:50]))
    history=SupportHistory.objects.filter(company_id=ticket.company_id,ticket=ticket).order_by("-created_at","-pk")[:100]
    return {**ticket_json(ticket,internal=internal),"messages":replies_json(ticket,replies),
            "before":str(replies[0].pk) if len(window)>50 else None,
            "history":[{"id":str(x.pk),"event":x.event,"side":x.actor_kind,"createdAt":x.created_at,
                        "previous":x.previous if internal else {k:v for k,v in x.previous.items() if k in ("status","priority")},
                        "current":x.current if internal else {k:v for k,v in x.current.items() if k in ("status","priority","files")}} for x in history]}


def page(request,q,project):
    pager=CorePagination()
    data=pager.paginate_queryset(q,request)
    response=pager.get_paginated_response([project(x) for x in data])
    response["Cache-Control"]="private, no-store"
    return response


def narrow(request,q):
    for param,opts in (("status",STATUSES),("category",CATEGORIES),("priority",PRIORITIES)):
        value=request.query_params.get(param)
        if value:
            q=q.filter(**{param:serializers.ChoiceField(choices=opts).run_validation(value)})
    return q


def ticket_file(ticket,file_id):
    result=SupportFile.objects.filter(company_id=ticket.company_id,pk=file_id,reply__company_id=ticket.company_id,
                                      reply__ticket=ticket).first()
    if result is None:
        raise NotFound("Вложение не найдено.")
    return result


def send_file(f):
    return HttpResponse(bytes(f.content),content_type="application/octet-stream",headers={
        "Content-Disposition":content_disposition_header(True,f.filename),"X-Content-Type-Options":"nosniff",
        "Cross-Origin-Resource-Policy":"same-origin","Cache-Control":"private, no-store",
        "Content-Security-Policy":"default-src 'none'; sandbox",
    })


class ClientTickets(APIView):
    parser_classes=FORMATS

    @extend_schema(operation_id="stage5_support_client_list",parameters=PAGE_PARAMETERS,responses=OpenApiTypes.OBJECT,tags=["Support"])
    def get(self,request):
        c=tenant_access(request)
        q=narrow(c,client_rows(c))
        search=c.query_params.get("search","").strip()
        if len(search)>100:
            raise ValidationError("Поисковый запрос должен быть не длиннее 100 символов.")
        if search:
            q=q.filter(subject__icontains=search)
        return page(c,q.select_related("specialist").order_by("-touched_at","pk"),ticket_json)

    @extend_schema(operation_id="stage5_support_client_create",request=SupportTicketInput,responses={201:OpenApiTypes.OBJECT},tags=["Support"])
    @transaction.atomic
    def post(self,request):
        c=tenant_access(request)
        data=prepare(SupportTicketInput,form_data(c))
        if not data["consentToTicketSharing"]:
            raise ValidationError("Подтвердите передачу содержания только этой заявки специалистам поддержки.")
        # Same caller's browser retry maps to exactly this case. Other clients,
        # companies and callers cannot reuse the derived id.
        pk=uuid.uuid5(uuid.NAMESPACE_URL,f"allmanager.support:{c.company.pk}:{c.user.pk}:{data['requestId']}")
        q=SupportTicket.objects.select_for_update()
        row,created=q.get_or_create(pk=pk,company=c.company,defaults={"requester":c.user,
            "subject":data["subject"],"category":data["category"],"priority":data["priority"],
            "consent_version":CONSENT_VERSION,"consent_at":timezone.now(),"touched_at":timezone.now()})
        if row.subject!=data["subject"] or row.category!=data["category"]:
            raise Conflict("Обращение уже было сохранено с другими данными.")
        write_reply(row,c.user,"client",data,initial=True)
        if created:
            audit(c,"support.open",row.pk,after={"category":row.category})
        return Response(ticket_json(row),status=201 if created else 200,headers=PRIVATE)


class ClientTicket(APIView):
    @extend_schema(operation_id="stage5_support_client_detail",parameters=[OpenApiParameter("before",str)],responses=OpenApiTypes.OBJECT,tags=["Support"])
    def get(self,request,pk):
        c=tenant_access(request)
        return Response(detail(ticket_for(c,pk),c),headers=PRIVATE)


class ClientReply(APIView):
    parser_classes=FORMATS
    @extend_schema(operation_id="stage5_support_client_reply",request=SupportReplyInput,responses={201:OpenApiTypes.OBJECT},tags=["Support"])
    @transaction.atomic
    def post(self,request,pk):
        c=tenant_access(request)
        row=ticket_for(c,pk,lock=True)
        reply,created=write_reply(row,c.user,"client",prepare(SupportReplyInput,form_data(c)))
        return Response(replies_json(row,[reply])[0],status=201 if created else 200,headers=PRIVATE)


class ClientTicketAction(APIView):
    @extend_schema(operation_id="stage5_support_client_action",request=SupportClientActionInput,responses=OpenApiTypes.OBJECT,tags=["Support"])
    @transaction.atomic
    def post(self,request,pk):
        c=tenant_access(request)
        row=ticket_for(c,pk,lock=True)
        return Response(ticket_json(operate(row,c.user,"client",prepare(SupportClientActionInput,c.data))),headers=PRIVATE)


class ClientTicketFile(APIView):
    @extend_schema(operation_id="stage5_support_client_file",responses={(200,"application/octet-stream"):OpenApiTypes.BINARY},tags=["Support"])
    def get(self,request,pk,file_id):
        c=tenant_access(request)
        return send_file(ticket_file(ticket_for(c,pk),file_id))


class InternalTickets(APIView):
    @extend_schema(operation_id="stage5_support_internal_list",parameters=PAGE_PARAMETERS[1:],responses=OpenApiTypes.OBJECT,tags=["Support"])
    def get(self,request):
        internal(request)
        q=narrow(request,SupportIndex.objects.all()).order_by("-touched_at","ticket_key")
        return page(request,q,index_json)


class InternalTicket(APIView):
    @extend_schema(operation_id="stage5_support_internal_detail",parameters=[REASON,OpenApiParameter("before",str)],responses=OpenApiTypes.OBJECT,tags=["Support"])
    def get(self,request,pk):
        from .access import company_scope
        actor,reason=internal(request,pk)
        item=locator(pk)
        with company_scope(item.company_key):
            row=internal_ticket(pk,item.company_key)
            reply=detail(row,request,internal=True)
            internal_audit(actor,"support.ticket_view",row,reason)
        return Response(reply,headers=PRIVATE)


class InternalReply(APIView):
    parser_classes=FORMATS
    @extend_schema(operation_id="stage5_support_internal_reply",parameters=[REASON],request=SupportReplyInput,responses={201:OpenApiTypes.OBJECT},tags=["Support"])
    def post(self,request,pk):
        from .access import company_scope
        actor,reason=internal(request,pk)
        item=locator(pk)
        with company_scope(item.company_key):
            row=internal_ticket(pk,item.company_key,lock=True)
            if row.specialist_id and row.specialist_id!=actor.pk and not actor.is_superuser:
                raise PermissionDenied("Ответить может назначенный специалист. Сначала оформите переназначение.")
            reply,created=write_reply(row,actor,"support",prepare(SupportReplyInput,form_data(request)))
            internal_audit(actor,"support.ticket_reply",row,reason,metadata={"replyId":str(reply.pk),"created":created})
            result=replies_json(row,[reply])[0]
        return Response(result,status=201 if created else 200,headers=PRIVATE)


class InternalTicketAction(APIView):
    @extend_schema(operation_id="stage5_support_internal_action",parameters=[REASON],request=SupportActionInput,responses=OpenApiTypes.OBJECT,tags=["Support"])
    def post(self,request,pk):
        from .access import company_scope
        actor,reason=internal(request,pk)
        item=locator(pk)
        command=prepare(SupportActionInput,request.data)
        with company_scope(item.company_key):
            row=internal_ticket(pk,item.company_key,lock=True)
            operate(row,actor,"support",command)
            internal_audit(actor,"support.ticket_"+command["action"],row,reason,metadata=snapshot(row))
            result=ticket_json(row,internal=True)
        return Response(result,headers=PRIVATE)


class InternalTicketFile(APIView):
    @extend_schema(operation_id="stage5_support_internal_file",parameters=[REASON],responses={(200,"application/octet-stream"):OpenApiTypes.BINARY},tags=["Support"])
    def get(self,request,pk,file_id):
        from .access import company_scope
        actor,reason=internal(request,pk)
        item=locator(pk)
        with company_scope(item.company_key):
            row=internal_ticket(pk,item.company_key)
            f=ticket_file(row,file_id)
            internal_audit(actor,"support.file_download",row,reason,metadata={"fileId":str(f.pk)})
            response=send_file(f)
        return response


class Specialists(APIView):
    @extend_schema(operation_id="stage5_support_specialists",responses=OpenApiTypes.OBJECT,tags=["Support"])
    def get(self,request):
        internal(request)
        users=eligible_specialists().order_by("first_name","last_name","pk")[:100]
        return Response({"items":[{"id":str(u.pk),"name":staff_name(u)} for u in users]},headers=PRIVATE)


ARTICLES=(
    {"id":"ticket","title":"Как создать обращение","category":"account","text":"Выберите категорию и приоритет, опишите ситуацию и приложите необходимые файлы. Специалисты видят только данные, которые вы передали в тикете. Не передавайте пароли, ключи и персональные данные других людей."},
    {"id":"attachments","title":"Какие файлы можно приложить","category":"technical","text":"До трёх PNG, JPEG или UTF-8 TXT. Не более 1 МБ на файл и 1,5 МБ суммарно на сообщение. Скачивание проверяет текущие права на тикет."},
    {"id":"reply","title":"Где прочитать ответ и открыть закрытый тикет","category":"account","text":"Ответ сохраняется в переписке и появляется во внутренних уведомлениях, пока у автора есть доступ к компании. Закрытый тикет можно открыть заново на странице поддержки."},
    {"id":"charge","title":"Почему в кабинете нет оплаты","category":"tariff","text":"Назначение тарифов на этом этапе выполняет платформа вручную. Эта версия не списывает деньги; не передавайте данные карты и не отправляйте средства по просьбе в тикете."},
    {"id":"service-status","title":"Как читать состояние сервисов","category":"technical","text":"Проверка показывает текущий ответ базы и кеша и свежесть зарегистрированного сигнала воркера. Состояние внешнего сервиса не подтверждается зелёным состоянием базы."},
)


class SupportHelp(APIView):
    @extend_schema(operation_id="stage5_support_help",parameters=[OpenApiParameter("search",str)],responses=OpenApiTypes.OBJECT,tags=["Support"])
    def get(self,request):
        query=request.query_params.get("search","").strip().casefold()
        if len(query)>100:
            raise ValidationError("Поисковый запрос должен быть не длиннее 100 символов.")
        return Response({"articles":[x for x in ARTICLES if not query or query in (x["title"]+" "+x["text"]).casefold()]},headers=PRIVATE)


def service_probe():
    from ..communications.models_delivery import CommunicationsWorkerHeartbeat

    checked=timezone.now()
    db="unavailable"
    heartbeat="not_verified"
    # A savepoint avoids leaving the surrounding request transaction unusable.
    try:
        with transaction.atomic(), connection.cursor() as cur:
            cur.execute("SELECT 1")
            if cur.fetchone()==(1,):
                db="available"
            pulse=CommunicationsWorkerHeartbeat.objects.filter(name="communications").values("checked_at","failed_count").first()
            if pulse:
                if pulse["checked_at"]<checked-timedelta(minutes=2):
                    heartbeat="stale"
                else:
                    heartbeat="degraded" if pulse["failed_count"] else "heartbeat_recent"
    except DatabaseError:
        pass
    live_cache="unavailable"
    try:
        k=f"support:probe:{uuid.uuid4()}"
        cache.set(k,"ok",timeout=10)
        if cache.get(k)=="ok":
            live_cache="available"
        cache.delete(k)
    except Exception:
        # Expose neither endpoint topology nor provider exceptions.
        pass
    return {"checkedAt":checked,"components":[{"key":"api","state":"responding"},
        {"key":"database","state":db},{"key":"cache","state":live_cache},
        {"key":"communicationsWorker","state":heartbeat},{"key":"externalProviders","state":"not_verified"}]}


class SupportStatus(APIView):
    @extend_schema(operation_id="stage5_support_status",responses=OpenApiTypes.OBJECT,tags=["Support"])
    def get(self,request):
        return Response(service_probe(),headers=PRIVATE)
