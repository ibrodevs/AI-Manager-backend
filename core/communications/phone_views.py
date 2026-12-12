import hashlib
import io
import wave
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from core import models as m, services as s
from core.api import context
from core.organization import StrictSerializer
from core.pagination import CorePagination
from core.serializers import serialize
from . import phone
from .models_phone import PhoneCallback, PhoneLeg, PhoneMedia, PhoneNote, PhonePolicy


class Routing(StrictSerializer):
    dialed = serializers.CharField(max_length=20)
    trunkId = serializers.CharField(max_length=80)
    externalId = serializers.RegexField(r"^[A-Za-z0-9_.:@+/-]+$", max_length=100)
    caller = serializers.CharField(max_length=20, required=False, allow_blank=True)
    pool = serializers.ChoiceField(("work", "demo"), default="work")
    direction = serializers.ChoiceField(("inbound", "outbound"), default="inbound")


class Lifecycle(StrictSerializer):
    dialed = serializers.CharField(max_length=20)
    trunkId = serializers.CharField(max_length=80)
    externalId = serializers.RegexField(r"^[A-Za-z0-9_.:@+/-]+$", max_length=100)
    pool = serializers.ChoiceField(("work", "demo"), default="work")
    eventId = serializers.RegexField(r"^[A-Za-z0-9_.:-]+$", max_length=105)
    event = serializers.ChoiceField(tuple(phone.OUTCOME))
    sequence = serializers.IntegerField(min_value=1, max_value=2_000_000)
    occurredAt = serializers.DateTimeField(required=False)


class LocalRoute(Routing):
    dialed = trunkId = None
    numberId = serializers.UUIDField()


class LocalEvent(Lifecycle):
    dialed = trunkId = None
    numberId = serializers.UUIDField()


class CallFilters(StrictSerializer):
    search = serializers.CharField(max_length=100, required=False, allow_blank=True)
    direction = serializers.ChoiceField(("inbound", "outbound", "unknown"), required=False)
    disposition = serializers.ChoiceField(("missed","failed","transferred","completed","ongoing","unknown"), required=False)
    branchId = serializers.UUIDField(required=False)
    assigneeId = serializers.IntegerField(min_value=1, required=False)
    limit = serializers.IntegerField(min_value=1,max_value=100,required=False)
    offset = serializers.IntegerField(min_value=0,max_value=100_000,required=False)


class UpdateCall(StrictSerializer):
    assigneeId = serializers.IntegerField(min_value=1,max_value=2**63-1,allow_null=True,required=False)
    contactId = serializers.UUIDField(allow_null=True,required=False)
    tags = serializers.ListField(child=serializers.CharField(max_length=40),max_length=15,required=False)
    rating = serializers.ChoiceField((-1,1),allow_null=True,required=False)
    ratingReason = serializers.CharField(max_length=200,allow_blank=True,required=False)


class Note(StrictSerializer):
    text=serializers.CharField(min_length=2,max_length=1000)


class Policy(StrictSerializer):
    pool=serializers.ChoiceField(("work","demo"),default="work")
    mode=serializers.ChoiceField(("operator","ivr","message","voicemail","callback"))
    operatorId=serializers.IntegerField(min_value=1,max_value=2**63-1,allow_null=True,required=False)
    maxQueue=serializers.IntegerField(min_value=0,max_value=40,default=8)
    assetRef=serializers.RegexField(r"^[A-Za-z0-9_.-]+$",max_length=80,required=False,allow_blank=True)


class AudioInput(StrictSerializer):
    audio=serializers.FileField()


def checked(klass, data):
    form = klass(data=data)
    form.is_valid(raise_exception=True)
    return form.validated_data


def operator_ctx(request):
    ctx = context(request)
    s.demand(ctx, "ops")
    return ctx


def by_id(ctx, pk, *, lock=False):
    qs = s.rows(ctx, m.Call)
    if lock:
        qs = qs.select_for_update()
    return get_object_or_404(qs, pk=pk)


def journal_row(call):
    leg=getattr(call,"phoneleg",None)
    if call.transferred: disposition="transferred"
    elif call.state=="failed": disposition="failed"
    elif call.outcome=="missed" or call.end_reason in ("no_answer","callback_requested"): disposition="missed"
    elif call.state=="ended" or call.ended_at: disposition="completed"
    elif leg: disposition="ongoing"
    else: disposition="unknown"
    return {**serialize(call), "direction": leg.direction if leg else "unknown",
            "disposition": disposition, "channelSource": leg.source if leg else "legacy",
            "pool": leg.pool if leg else "unknown",
            "branchId": str(call.number.branch_id) if call.number_id and call.number.branch_id else None,
            "companyId": str(call.company_id), "routeState": leg.route_state if leg else None,
            "assigneeName": call.assignee.get_full_name() or call.assignee.email if call.assignee_id else None}


def shape_detail(ctx, call):
    events=m.CallEvent.objects.filter(company=ctx.company,call=call).order_by("occurred_at","sequence","pk")[:150]
    transfers=m.CallTransfer.objects.filter(company=ctx.company,call=call).order_by("requested_at","pk")[:100]
    notes=PhoneNote.objects.filter(company=ctx.company,call=call).select_related("author").order_by("created_at")[:100]
    recordings=m.CallRecording.objects.filter(company=ctx.company,call=call,status="ready").filter(
        Q(retention_until__isnull=True)|Q(retention_until__gt=timezone.now())
    ).filter(phonemedia__company=ctx.company).order_by("created_at")[:10]
    leads=s.rows(ctx,m.Lead).filter(source_id=call.pk,source="call").order_by("created_at")[:30]
    linked=s.rows(ctx,m.Contact).filter(pk=call.contact_id).first() if call.contact_id else None
    cb=PhoneCallback.objects.filter(company=ctx.company,call=call).first()
    members=m.Membership.objects.filter(company=ctx.company,disabled_at=None,removed_at=None).exclude(role="accountant")
    return {**journal_row(call),
            "events":[{"kind": e.kind,"at":e.occurred_at,"sequence":e.sequence,"state":e.result} for e in events],
            "transfers":[{"id": str(t.pk),"status":t.status,"operator":t.target_name,"at":t.requested_at} for t in transfers],
            "notes":[{"id":str(n.pk),"text":n.text,"author":n.author.get_full_name() if n.author else "",
                      "at":n.created_at} for n in notes],
            "recordings":[{"id":str(r.pk),"mime":r.format,"bytes":r.size_bytes,"durationMs":r.duration_ms,
                            "source":r.phonemedia.source} for r in recordings],
            "leads":[{"id":str(l.pk),"title":l.title,"status":l.status} for l in leads],
            "contactId":str(linked.pk) if linked else None,
            "callbackState":cb.state if cb else None,
            "canAssign":ctx.member.role in ("owner","admin"),
            "assignees":[{"id":x.user_id,"name":x.display_name or x.user.get_full_name() or x.user.email}
                         for x in members.select_related("user")[:100]] if ctx.member.role in ("owner","admin") else []}


class GatewayRoute(APIView):
    authentication_classes=[]
    permission_classes=[AllowAny]
    @extend_schema(request=Routing,responses=OpenApiTypes.OBJECT)
    def post(self,request):
        phone.gateway_verified(request)
        return Response(phone.receive_route(checked(Routing,request.data),source="gateway"))


class GatewayEvents(GatewayRoute):
    @extend_schema(request=Lifecycle,responses=OpenApiTypes.OBJECT)
    def post(self,request):
        phone.gateway_verified(request)
        return Response(phone.receive_event(checked(Lifecycle,request.data),source="gateway"))


class SyntheticRoute(APIView):
    @extend_schema(request=LocalRoute,responses=OpenApiTypes.OBJECT)
    def post(self,request):
        if not phone.synthetic_allowed(): raise NotFound()
        ctx=operator_ctx(request)
        s.demand(ctx,"edit_ops")
        return Response(phone.receive_route(checked(LocalRoute,request.data),source="synthetic",tenant=ctx.company))


class SyntheticEvent(APIView):
    @extend_schema(request=LocalEvent,responses=OpenApiTypes.OBJECT)
    def post(self,request):
        if not phone.synthetic_allowed(): raise NotFound()
        ctx=operator_ctx(request)
        s.demand(ctx,"edit_ops")
        return Response(phone.receive_event(checked(LocalEvent,request.data),source="synthetic",tenant=ctx.company))


def search_rows(ctx,data):
    rows=s.rows(ctx,m.Call).select_related("number","assignee","contact","phoneleg").order_by("-started_at","-pk")
    if data.get("search"):
        term=data["search"]
        rows=rows.filter(Q(caller__icontains=term)|Q(contact__name__icontains=term))
    if data.get("direction"):
        d=data["direction"]
        rows=rows.filter(phoneleg__isnull=True) if d=="unknown" else rows.filter(phoneleg__direction=d)
    if data.get("branchId"): rows=rows.filter(number__branch_id=data["branchId"])
    if data.get("assigneeId"): rows=rows.filter(assignee_id=data["assigneeId"])
    d=data.get("disposition")
    if d=="missed": rows=rows.filter(Q(outcome="missed")|Q(end_reason__in=("no_answer","callback_requested"))).exclude(state="failed").exclude(transferred=True)
    elif d=="failed": rows=rows.filter(state="failed",transferred=False)
    elif d=="transferred": rows=rows.filter(transferred=True)
    elif d=="completed": rows=rows.filter(state="ended",transferred=False).exclude(Q(outcome="missed")|Q(end_reason__in=("no_answer","callback_requested")))
    elif d=="ongoing": rows=rows.filter(state__in=phone.OPEN,phoneleg__isnull=False,transferred=False)
    elif d=="unknown": rows=rows.filter(phoneleg__isnull=True,ended_at__isnull=True,state__in=phone.OPEN,transferred=False)
    return rows


class Journal(APIView):
    @extend_schema(operation_id="communications_phone_journal",parameters=[CallFilters],responses=OpenApiTypes.OBJECT)
    def get(self,request):
        ctx=operator_ctx(request)
        data=checked(CallFilters,request.query_params.dict())
        paginator=CorePagination()
        rows=paginator.paginate_queryset(search_rows(ctx,data),request)
        return paginator.get_paginated_response([journal_row(row) for row in rows])


class Detail(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self,request,pk):
        ctx=operator_ctx(request)
        return Response(shape_detail(ctx,by_id(ctx,pk)))

    @extend_schema(request=UpdateCall,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def patch(self,request,pk):
        ctx=operator_ctx(request)
        call=by_id(ctx,pk,lock=True)
        data=checked(UpdateCall,request.data)
        if any(k in data for k in ("assigneeId","contactId")): s.demand(ctx,"edit_ops")
        fields=[]
        if "assigneeId" in data:
            user_id=data["assigneeId"]
            if user_id is not None:
                member=get_object_or_404(m.Membership.objects.exclude(role="accountant"), company=ctx.company,
                    disabled_at=None,removed_at=None,user_id=user_id)
                if call.number_id and call.number.branch_id and member.branch_ids and str(call.number.branch_id) not in member.branch_ids:
                    raise ValidationError({"assigneeId":"Сотрудник не закреплён за филиалом."})
            before=call.assignee_id
            call.assignee_id=user_id
            fields.append("assignee")
            s.audit(ctx,"phone.assign",call.pk,before={"assigneeId":before},after={"assigneeId":user_id})
        if "contactId" in data:
            c=data["contactId"]
            call.contact=get_object_or_404(m.Contact,company=ctx.company,pk=c) if c else None
            fields.append("contact")
        if "tags" in data:
            call.flags=list(dict.fromkeys(data["tags"]))
            fields.append("flags")
        if "rating" in data:
            call.rating=data["rating"]
            call.rating_reason=data.get("ratingReason","")
            fields.extend(("rating","rating_reason"))
        if fields:
            call.save(update_fields=fields)
            s.audit(ctx,"phone.update",call.pk,after={"fields":fields})
        return Response(shape_detail(ctx,call))


class NoteView(APIView):
    @extend_schema(request=Note,responses={201:OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self,request,pk):
        ctx=operator_ctx(request)
        call=by_id(ctx,pk,lock=True)
        note=PhoneNote.objects.create(company=ctx.company,call=call,author=ctx.user,text=checked(Note,request.data)["text"])
        s.audit(ctx,"phone.note",note.pk)
        return Response({"id":str(note.pk)},status=201)


class CallbackView(APIView):
    @extend_schema(request=None,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self,request,pk):
        ctx=operator_ctx(request)
        company=m.Company.objects.select_for_update().get(pk=ctx.company.pk)
        call=by_id(ctx,pk,lock=True)
        task=phone.callback_for(company,call)
        s.audit(ctx,"phone.callback",call.pk)
        return Response({"state":task.state,"leadId":str(task.lead_id) if task.lead_id else None})


class Export(APIView):
    @extend_schema(parameters=[CallFilters],responses=OpenApiTypes.OBJECT)
    def get(self,request):
        ctx=operator_ctx(request)
        s.demand(ctx,"owner")
        rows=search_rows(ctx,checked(CallFilters,request.query_params.dict()))[:1000]
        s.audit(ctx,"phone.export",ctx.company.pk)
        return Response({"records":[journal_row(c) for c in rows],"maxRecords":1000},
            headers={"Content-Disposition":"attachment; filename=phone-journal.json","Cache-Control":"private, no-store"})


class Policies(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self,request):
        ctx=operator_ctx(request)
        s.demand(ctx,"owner")
        lines=[]
        for n in m.PhoneNumber.objects.filter(company=ctx.company).select_related("phonepolicy")[:100]:
            p=getattr(n,"phonepolicy",None)
            lines.append({"id":str(n.pk),"number":n.e164,"lines":n.lines,"mode":p.mode if p else None,"pool":p.pool if p else None,
                          "operatorId":p.operator_id if p else None,"maxQueue":p.max_queue if p else 8,
                          "assetRef":p.asset_ref if p else ""})
        return Response({"lines":lines,"externalVerified":False,"browserCalls":False})


class PolicyDetail(APIView):
    @extend_schema(request=Policy,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def put(self,request,pk):
        ctx=operator_ctx(request)
        s.demand(ctx,"owner")
        n=get_object_or_404(m.PhoneNumber,company=ctx.company,pk=pk)
        data=checked(Policy,request.data)
        phone.company_scope(n,data["pool"])
        uid=data.get("operatorId")
        if uid is not None:
            get_object_or_404(m.Membership.objects.exclude(role="accountant"),company=ctx.company,user_id=uid,
                              disabled_at=None,removed_at=None)
        obj,_=PhonePolicy.objects.update_or_create(company=ctx.company,number=n,defaults={
            "mode":data["mode"],"pool":data["pool"],"operator_id":uid,
            "asset_ref":data.get("assetRef",""),"max_queue":data["maxQueue"]})
        s.audit(ctx,"phone.policy",obj.pk)
        return Response({"configured":True,"externalVerified":False})


class Download(APIView):
    @extend_schema(responses={(200,"audio/wav"):OpenApiTypes.BINARY})
    def get(self,request,pk,recording):
        ctx=operator_ctx(request)
        call=by_id(ctx,pk)
        record=get_object_or_404(m.CallRecording.objects.filter(Q(retention_until__isnull=True)|Q(retention_until__gt=timezone.now())),
                                 company=ctx.company,call=call,pk=recording,status="ready")
        from ..platform5.plans_guard import recording_available
        if not recording_available(ctx.company.pk,record.created_at):
            raise NotFound()
        media=get_object_or_404(PhoneMedia,company=ctx.company,recording=record)
        download=request.query_params.get("download")=="1"
        s.audit(ctx,"phone.recording.download" if download else "phone.recording.play",record.pk)
        return HttpResponse(bytes(media.data),content_type=record.format,headers={
            "Cache-Control":"private, no-store, max-age=0","X-Content-Type-Options":"nosniff",
            "Content-Disposition":("attachment" if download else "inline")+'; filename="call.wav"',
            "Cross-Origin-Resource-Policy":"same-origin"})


class SyntheticAudio(APIView):
    parser_classes=[MultiPartParser]
    @extend_schema(request=AudioInput,responses={201:OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self,request,pk):
        if not phone.synthetic_allowed(): raise NotFound()
        ctx=operator_ctx(request)
        s.demand(ctx,"owner")
        call=by_id(ctx,pk,lock=True)
        get_object_or_404(PhoneLeg,company=ctx.company,call=call,source="synthetic")
        f=checked(AudioInput,request.data)["audio"]
        if not 44 <= f.size <= 1024*1024:
            raise ValidationError("Лимит fixture audio — 1 MiB.")
        data=f.read(1024*1024+1)
        try:
            with wave.open(io.BytesIO(data),"rb") as w:
                frames,rate=w.getnframes(),w.getframerate()
                if not (frames and rate in (8000,16000,24000,44100,48000) and w.getsampwidth()==2 and w.getnchannels() in (1,2)):
                    raise ValueError()
                if len(w.readframes(frames))!=frames*w.getsampwidth()*w.getnchannels():
                    raise ValueError()
                duration=round(frames*1000/rate)
        except (wave.Error,EOFError,ValueError,OverflowError):
            raise ValidationError("Ожидается синтетический PCM WAV.") from None
        record,_=m.CallRecording.objects.update_or_create(company=ctx.company,call=call,channel="mixed",defaults={
            "object_key":f"tenant/{ctx.company.pk}/phone-fixture/{call.pk}/mixed.wav","format":"audio/wav","size_bytes":len(data),
            "checksum_sha256":hashlib.sha256(data).hexdigest(),"duration_ms":duration,"status":"ready",
            "retention_until":timezone.now()+timedelta(days=1),"uploaded_at":timezone.now()})
        PhoneMedia.objects.update_or_create(company=ctx.company,recording=record,defaults={"data":data,"source":"synthetic"})
        s.audit(ctx,"phone.fixture_audio",record.pk)
        return Response({"recordingId":str(record.pk),"source":"synthetic"},status=201)
