"""Approved official channels: tenant configuration, webhook auth and Inbox bridge."""
import hashlib
import hmac
import json
import os
import re
from datetime import datetime, timedelta

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.exceptions import RequestDataTooBig
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from drf_spectacular.utils import extend_schema, OpenApiTypes
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import models as m, services as s
from ..middleware import set_tenant
from .channels_protocol import Incoming, META, MAX_ATTACHMENT, MAX_BODY, PROVIDERS, normalize, peer
from .channels_transport import FILES, DeliveryUnknown, Rejected, get_media, official_send
from .delivery import Outcome, REF, RetryableDelivery, record_receipt
from .models_channels import ChannelBinding, ChannelReceipt
from .models_delivery import DeliveryJob

DIGITS=re.compile(r"^[1-9][0-9]{0,39}$")
TOKEN=re.compile(r"^[A-Za-z0-9_:.|+/-]{12,800}$")
SECRET=re.compile(r"^[A-Za-z0-9_.:\-]{16,160}$")
SUBSCRIPTION_TIMEOUT=timedelta(hours=24)


def approved(provider):
    raw=getattr(settings,"COMM_CHANNELS_OFFICIAL_PROVIDERS",os.getenv("COMM_CHANNELS_OFFICIAL_PROVIDERS",""))
    return bool(getattr(settings,"COMMUNICATIONS_OUTBOUND_ENABLED",False) and provider in str(raw).split(","))


def encryption():
    key=getattr(settings,"COMM_CHANNELS_FERNET_KEY",os.getenv("COMM_CHANNELS_FERNET_KEY",""))
    try: return Fernet(key.encode("ascii"))
    except (AttributeError,ValueError): return None


def credentials(binding):
    vault=encryption()
    if not vault or not binding.credentials: return None
    try: return json.loads(vault.decrypt(bytes(binding.credentials)))
    except (InvalidToken,TypeError,ValueError): return None


def same(a,b):
    return isinstance(a,str) and isinstance(b,str) and hmac.compare_digest(a.encode(),b.encode())


def webhook_path(binding):
    return f"/api/v1/communications/channels/webhooks/{binding.company_id}/{binding.pk}/"


def connection_state(binding):
    if binding.disconnected_at: return "disconnected"
    if not credentials(binding): return "blocked"
    return binding.status


def info(binding):
    return {"id":str(binding.pk),"provider":binding.provider,"accountId":binding.account_id,"status":connection_state(binding),
            "challengeAt":binding.challenge_at,"inboundAt":binding.inbound_at,"webhookPath":webhook_path(binding),
            "outboundEnabled":connection_state(binding)=="verified_inbound" and approved(binding.provider)}


def manage(request,write=False):
    from ..api import context
    ctx=context(request)
    if ctx.member.role not in {"owner","admin"} or write and ctx.member.role!="owner":
        raise PermissionDenied("Управляет собственник компании.")
    return ctx


def active(company_id,provider):
    return ChannelBinding.objects.filter(company_id=company_id,provider=provider,disconnected_at=None).first()


class ConnectionInput(serializers.Serializer):
    accountId=serializers.RegexField(DIGITS)
    token=serializers.RegexField(TOKEN,write_only=True)
    verificationSecret=serializers.RegexField(SECRET,write_only=True)
    signingSecret=serializers.RegexField(SECRET,required=False,write_only=True)
    confirmationCode=serializers.RegexField(r"^[A-Za-z0-9_\-]{3,160}$",required=False,write_only=True)


class Connections(APIView):
    @extend_schema(operation_id="stage4_channels_list",responses=OpenApiTypes.OBJECT)
    def get(self,request):
        ctx=manage(request)
        rows={r.provider:r for r in ChannelBinding.objects.filter(company=ctx.company,disconnected_at__isnull=True)}
        return Response({"items":[info(rows[p]) if p in rows else {"provider":p,"status":"disconnected","outboundEnabled":False} for p in PROVIDERS]})


class Connection(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self,request,provider):
        ctx=manage(request)
        if provider not in PROVIDERS: raise NotFound()
        binding=active(ctx.company.pk,provider)
        return Response(info(binding) if binding else {"provider":provider,"status":"disconnected","outboundEnabled":False})

    @extend_schema(request=ConnectionInput,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def put(self,request,provider):
        ctx=manage(request,True)
        if provider not in PROVIDERS: raise NotFound()
        from ..platform5.plans_guard import ensure_capability
        ensure_capability(ctx.company.pk,"channels",provider)
        data=ConnectionInput(data=request.data)
        data.is_valid(raise_exception=True)
        cfg=dict(data.validated_data)
        account=cfg.pop("accountId")
        if provider=="telegram" and not re.fullmatch(r"[A-Za-z0-9_-]{16,160}",cfg["verificationSecret"]):
            raise ValidationError("Webhook secret Telegram: A–Z, a–z, 0–9, _ и -.")
        if provider=="telegram" and not re.fullmatch(re.escape(account)+r":[A-Za-z0-9_-]{15,150}",cfg["token"]):
            raise ValidationError("ID бота должен совпадать с ID официального токена BotFather.")
        if provider in META and not cfg.get("signingSecret"):
            raise ValidationError("Для Meta требуется App Secret для проверки подписи.")
        if provider=="vk" and not cfg.get("confirmationCode"):
            raise ValidationError("Нужен код подтверждения Callback API.")
        key=encryption()
        if not key:
            return Response({"detail":"Закрытое хранилище токенов не настроено.","code":"channel_vault_unavailable"},status=503)
        m.Company.objects.select_for_update().get(pk=ctx.company.pk)
        binding=active(ctx.company.pk,provider)
        if binding and binding.account_id!=account:
            binding.credentials=b""
            binding.disconnected_at=timezone.now()
            binding.status="disconnected"
            binding.save(update_fields=["credentials","status","disconnected_at"])
            binding=None
        binding=binding or ChannelBinding(company=ctx.company,provider=provider,account_id=account)
        binding.credentials=key.encrypt(json.dumps(cfg).encode())
        binding.status="awaiting_webhook"
        binding.challenge_at=None
        binding.inbound_at=None
        binding.save()
        s.audit(ctx,"channel.configure",provider,after={"bindingId":str(binding.pk)})
        return Response(info(binding))

    @extend_schema(responses={204:None})
    @transaction.atomic
    def delete(self,request,provider):
        ctx=manage(request,True)
        m.Company.objects.select_for_update().get(pk=ctx.company.pk)
        binding=active(ctx.company.pk,provider)
        if not binding: return Response(status=204)
        binding.status="disconnected"
        binding.credentials=b""
        binding.disconnected_at=timezone.now()
        binding.save(update_fields=["status","credentials","disconnected_at"])
        s.audit(ctx,"channel.disconnect",provider,after={"bindingId":str(binding.pk)})
        return Response(status=204)


def locate(company_id,binding_id):
    # Route selector grants no authority; verification below is required before
    # creating tenant events or confirming a provider challenge.
    set_tenant(company_id)
    if not m.Company.objects.filter(pk=company_id,archived_at__isnull=True).exclude(status__in=("closed","suspended")).exists():
        raise NotFound()
    binding=ChannelBinding.objects.filter(company_id=company_id,pk=binding_id,disconnected_at__isnull=True).first()
    if not binding: raise NotFound()
    cfg=credentials(binding)
    if not cfg: raise NotFound()
    return binding,cfg


def marker(binding,challenge=False):
    if challenge:
        ChannelBinding.objects.filter(pk=binding.pk,company_id=binding.company_id,disconnected_at=None).update(challenge_at=timezone.now())
        ChannelBinding.objects.filter(pk=binding.pk,company_id=binding.company_id,status="awaiting_webhook").update(status="webhook_challenged")
    else:
        ChannelBinding.objects.filter(pk=binding.pk,company_id=binding.company_id,disconnected_at=None).update(status="verified_inbound",inbound_at=timezone.now())


def pending_receipt(binding,event):
    reference=event.ref
    if not REF.fullmatch(reference): return
    ChannelReceipt.objects.get_or_create(company_id=binding.company_id,binding=binding,provider_ref=reference,status=event.status,
                                         defaults={"peer":event.peer})
    if event.status=="accepted": return
    for job in DeliveryJob.objects.filter(company_id=binding.company_id,kind="inbox.provider_reply",provider_ref=reference)[:5]:
        message=m.Message.objects.select_related("conversation").filter(company_id=binding.company_id,pk=job.payload.get("message_id"),direction="out").first()
        if not message or message.conversation.channel!=binding.provider: continue
        expected=f"{binding.pk}:"
        if not message.conversation.external_id.startswith(expected): continue
        dest=message.conversation.external_id[len(expected):]
        if event.peer and event.peer!=dest: continue
        record_receipt(binding.company_id,job.pk,event.status,provider_ref=reference,detail="provider_receipt")


def accept_event(binding,event,cfg,*,allow_media=True):
    from .inbox import ingest, safe_file
    if not event.body and not event.attachment: return False
    digest=hashlib.sha256(event.event_id.encode()).hexdigest()
    _, first=ChannelReceipt.objects.get_or_create(company_id=binding.company_id,binding=binding,
        provider_ref=digest,status="inbound",defaults={"peer":event.peer})
    if not first: return True
    files=[]
    placeholder=""
    if event.attachment:
        if allow_media and approved(binding.provider):
            try:
                incoming=get_media(*event.attachment,cfg["token"])
                files=[safe_file(incoming)]
            except (DeliveryUnknown,Rejected,RetryableDelivery,ValidationError):
                placeholder="Вложение провайдера недоступно или не прошло проверку формата."
        else:
            placeholder="Внешнее вложение не загружено: транспорт не разрешён или исчерпан лимит пакета."
    thread=f"{binding.pk}:{event.peer}"
    event_id=f"{binding.pk}:{digest[:35]}"
    conversation,message,created=ingest(binding.company_id,binding.provider,thread,event_id,
        "\n".join(t for t in [event.body,placeholder] if t),attachments=files or ())
    if created and event.when:
        locked=m.Conversation.objects.select_for_update().get(company_id=binding.company_id,pk=conversation.pk)
        state=dict(locked.dialog_state)
        raw=state.get("official_inbound_at")
        previous=datetime.fromisoformat(raw) if raw else None
        if not previous or event.when>previous:
            state["official_inbound_at"]=event.when.isoformat()
            locked.dialog_state=state
            locked.window_expires_at=event.when+SUBSCRIPTION_TIMEOUT
            locked.save(update_fields=["dialog_state","window_expires_at"])
    return True


@extend_schema(auth=[])
class Webhook(APIView):
    permission_classes=[AllowAny]
    authentication_classes=[]
    throttle_classes=[]

    @extend_schema(responses={(200,"text/plain"):OpenApiTypes.STR})
    @transaction.atomic
    def get(self,request,company_id,binding_id):
        binding,cfg=locate(company_id,binding_id)
        challenge=request.query_params.get("hub.challenge","")
        if binding.provider not in META or request.query_params.get("hub.mode")!="subscribe" or not same(request.query_params.get("hub.verify_token"),cfg.get("verificationSecret")) or not re.fullmatch(r"[A-Za-z0-9_-]{1,160}",challenge):
            raise NotFound()
        marker(binding,True)
        return HttpResponse(challenge,content_type="text/plain",headers={"Cache-Control":"no-store"})

    @extend_schema(request=OpenApiTypes.OBJECT,responses={(200,"text/plain"):OpenApiTypes.STR})
    @transaction.atomic
    def post(self,request,company_id,binding_id):
        if request.content_type!="application/json": raise NotFound()
        binding,cfg=locate(company_id,binding_id)
        try: body=request.body
        except RequestDataTooBig: return Response(status=413)
        if len(body)>MAX_BODY: return Response(status=413)
        provider=binding.provider
        if provider in META:
            signature="sha256="+hmac.new(cfg["signingSecret"].encode(),body,hashlib.sha256).hexdigest()
            if not same(request.headers.get("X-Hub-Signature-256"),signature): raise NotFound()
        if provider=="telegram" and not same(request.headers.get("X-Telegram-Bot-Api-Secret-Token"),cfg.get("verificationSecret")):
            raise NotFound()
        try: payload=json.loads(body)
        except (ValueError,UnicodeError,RecursionError): return Response(status=400)
        if not isinstance(payload,dict): return Response(status=400)
        if provider=="vk":
            if peer(payload.get("group_id"))!=binding.account_id or not same(payload.get("secret"),cfg.get("verificationSecret")):
                raise NotFound()
            if payload.get("type")=="confirmation":
                # The official SDK recommends matching group and secret even
                # for confirmation. This probe is not a verified message.
                marker(binding,True)
                return HttpResponse(cfg["confirmationCode"],content_type="text/plain")
        from itertools import islice
        events=list(islice(normalize(provider,binding.account_id,payload,timezone.now()),31))
        if len(events)>30:
            return Response({"detail":"Пакет событий превышает допустимый предел."},status=413)
        changed=False
        media_available=True
        for event in events:
            if isinstance(event,Incoming):
                changed=accept_event(binding,event,cfg,allow_media=media_available) or changed
                if event.attachment: media_available=False
            else: pending_receipt(binding,event)
        if changed: marker(binding)
        return HttpResponse("ok",content_type="text/plain")


def channel_send_enabled(company_id,channel):
    binding=active(company_id,channel) if channel in PROVIDERS and approved(channel) else None
    return bool(binding and connection_state(binding)=="verified_inbound")


@transaction.atomic
def prepare_dispatch(job,message,files):
    set_tenant(job.company_id)
    channel=message.conversation.channel
    from ..platform5.plans_guard import PlanDenied, ensure_capability
    try:
        ensure_capability(job.company_id,"channels",channel,lock=False)
        ensure_capability(job.company_id,"features","inbox",lock=False)
    except PlanDenied:
        return Outcome.blocked("plan_channel_unavailable")
    if not approved(channel): return Outcome.blocked("provider_unapproved")
    if message.company_id!=job.company_id or message.conversation.company_id!=job.company_id or message.direction!="out" or message.author!="operator":
        return Outcome.blocked("manual_scope_required")
    binding=active(job.company_id,channel)
    if not binding or binding.status!="verified_inbound" or not (cfg:=credentials(binding)):
        return Outcome.blocked("provider_disconnected")
    prefix=f"{binding.pk}:"
    external=message.conversation.external_id
    if not external.startswith(prefix) or not (dest:=peer(external[len(prefix):])):
        return Outcome.blocked("provider_thread_unverified")
    raw=message.conversation.dialog_state.get("official_inbound_at")
    if not raw: return Outcome.blocked("provider_thread_unverified")
    # Do not use the published edit, current timeline or the last operator
    # reply to reopen a provider conversation window.
    if channel in META and timezone.now()>=datetime.fromisoformat(raw)+SUBSCRIPTION_TIMEOUT:
        return Outcome.blocked("provider_window_closed")
    files=list(files)
    if len(files)>1: return Outcome.blocked("provider_multiple_files_unavailable")
    file=None
    if files:
        item=files[0]
        if item.company_id!=job.company_id or item.message_id!=message.pk or item.media_type not in FILES or not 0<item.size<=MAX_ATTACHMENT:
            return Outcome.blocked("provider_attachment_unavailable")
        file=(item.name,item.media_type,bytes(item.content))
    body=message.body.strip()
    cap=(1024 if file else 1000 if channel in {"facebook","instagram"} else 4000)
    if len(body.encode("utf-16-le"))//2>cap: return Outcome.blocked("provider_text_limit")
    return channel,binding.pk,binding.account_id,dest,body,file,cfg["token"]


def dispatch_inbox_message(job,message,files):
    prepared=prepare_dispatch(job,message,files)
    if isinstance(prepared,Outcome): return prepared
    channel,binding_id,account,dest,body,file,token=prepared
    try: outcome=official_send(channel,account,dest,body,file,token,job)
    except Rejected as exc: return Outcome.dead(str(exc))
    except DeliveryUnknown: return Outcome.unknown("provider_ack_unknown")
    if outcome.status=="accepted":
        with transaction.atomic():
            set_tenant(job.company_id)
            evidence=ChannelReceipt.objects.filter(company_id=job.company_id,binding_id=binding_id,provider_ref=outcome.provider_ref).order_by("created_at")
            found={item.status for item in evidence if not item.peer or item.peer==dest}
        if "delivered" in found: return Outcome.delivered("provider_receipt",outcome.provider_ref)
        if "dead" in found: return Outcome.dead("provider_receipt",outcome.provider_ref)
    return outcome
