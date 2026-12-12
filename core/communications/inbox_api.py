"""Authenticated staff surface for the canonical Inbox."""
from datetime import datetime, timezone as utc

from django.db import transaction
from django.db.models import Count, DateTimeField, Exists, F, OuterRef, Q, Subquery, Value
from django.db.models.functions import Coalesce
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import models as m
from .. import services as svc
from ..api import context
from ..organization import StrictSerializer, prepare
from ..pagination import CorePagination
from . import inbox
from .models_inbox import InboxAction, InboxFile, InboxRead


class InboxActionInput(StrictSerializer):
    action = serializers.ChoiceField(choices=("assign","take","transfer","release","close","reopen"))
    assigneeId = serializers.IntegerField(min_value=1,max_value=2**63-1,required=False)


class InboxReadInput(StrictSerializer):
    through = serializers.UUIDField()


class InboxLeadInput(StrictSerializer):
    title = serializers.CharField(max_length=200)


class InboxReplyInput(StrictSerializer):
    idempotencyKey = serializers.CharField(max_length=80)
    body = serializers.CharField(max_length=4000,allow_blank=True,default="")
    attachments = serializers.ListField(child=serializers.FileField(),required=False)


def ctx(request):
    c=context(request)
    svc.demand(c,"ops")
    return c


def visible(c):
    return svc.rows(c,m.Conversation)


def conv_for(c,pk,*,lock=False):
    q=visible(c).filter(pk=pk)
    if lock:
        q=q.select_for_update()
    conv=q.first()
    if conv is None:
        raise NotFound("Диалог не найден.")
    return conv


def unseen(c):
    read=InboxRead.objects.filter(company=c.company,conversation_id=OuterRef("conversation_id"),user=c.user)
    return m.Message.objects.filter(company=c.company,direction="in").annotate(
        read_stamp=Coalesce(Subquery(read.values("read_at")[:1],output_field=DateTimeField()),
                           Value(datetime(1970,1,1,tzinfo=utc.utc)))).filter(created_at__gt=F("read_stamp"))


def brief(c,conv,count,*,contacts=None):
    contact=None
    if conv.contact_id:
        contact=contacts.get(conv.contact_id) if contacts is not None else svc.rows(c,m.Contact).filter(pk=conv.contact_id).first()
    return {"id":str(conv.pk),"channel":conv.channel,"state":conv.state,
        "assigneeId":str(conv.assignee_id) if conv.assignee_id else None,
        "contact":({"id":str(contact.pk),"name":contact.name,"phone":contact.phone} if contact else None),
        "lastMessage":conv.last_message[:240],"lastMessageAt":conv.last_message_at,"unread":count,
        "needsHuman":conv.needs_human,"tags":conv.tags}


def opt(request,key,choices,default=None):
    raw=request.query_params.get(key)
    return serializers.ChoiceField(choices=choices).run_validation(raw) if raw else default


def recent_messages(conv, older=None, size=50):
    q=m.Message.objects.filter(company_id=conv.company_id,conversation=conv)
    if older:
        point=q.filter(pk=older).first()
        if point is None:
            raise NotFound("Курсор не найден.")
        q=q.filter(Q(created_at__lt=point.created_at)|Q(created_at=point.created_at,pk__lt=point.pk))
    values=list(q.select_related("conversation").order_by("-created_at","-pk")[:size+1])
    has_older=len(values)>size
    return list(reversed(values[:size])),str(values[size-1].pk) if has_older else None


class InboxList(APIView):
    @extend_schema(operation_id="communications_inbox_list", parameters=[
        OpenApiParameter("channel",str), OpenApiParameter("search",str),OpenApiParameter("status",str),
        OpenApiParameter("scope",str),OpenApiParameter("assigneeId",str),OpenApiParameter("unread",str),
        OpenApiParameter("limit",int),OpenApiParameter("offset",int),
    ], responses=OpenApiTypes.OBJECT)
    def get(self,request):
        c=ctx(request)
        q=visible(c)
        unseen_all=unseen(c).filter(conversation_id__in=q.values("pk"))
        total=unseen_all.count()
        archive=opt(c,"scope",("active","archive","all"),"active")
        if archive=="active":
            q=q.exclude(state="closed")
        elif archive=="archive":
            q=q.filter(state="closed")
        state=opt(c,"status",("operator","closed","ai","draft"))
        if state:
            q=q.filter(state=state)
        channel=opt(c,"channel",inbox.CHANNELS)
        if channel:
            q=q.filter(channel=channel)
        who=c.query_params.get("assigneeId")
        if who=="unassigned":
            q=q.filter(assignee__isnull=True)
        elif who:
            who=serializers.IntegerField(min_value=1,max_value=2**63-1).run_validation(who)
            q=q.filter(assignee_id=who)
        if opt(c,"unread",("1","0"),"0")=="1":
            q=q.filter(Exists(unseen(c).filter(conversation_id=OuterRef("pk"))))
        text=c.query_params.get("search","").strip()
        if len(text)>100:
            raise ValidationError("Поиск не более 100 символов.")
        if text:
            content=m.Message.objects.filter(company=c.company,conversation_id=OuterRef("pk"),body__icontains=text)
            q=q.filter(Q(last_message__icontains=text)|Q(contact__name__icontains=text)|Q(contact__phone__icontains=text)
                       | Q(Exists(content)))
        pager=CorePagination()
        rows=list(pager.paginate_queryset(q.order_by("-last_message_at","-pk"),c))
        counts={x["conversation_id"]:x["total"] for x in unseen(c).filter(conversation_id__in=[r.pk for r in rows])
                .values("conversation_id").annotate(total=Count("pk"))}
        contacts=svc.rows(c,m.Contact).filter(pk__in=[r.contact_id for r in rows if r.contact_id]).in_bulk()
        result=pager.get_paginated_response([brief(c,x,counts.get(x.pk,0),contacts=contacts) for x in rows])
        result.data["unread"]=total
        return result


class InboxDetail(APIView):
    @extend_schema(operation_id="communications_inbox_detail", parameters=[OpenApiParameter("before",str)], responses=OpenApiTypes.OBJECT)
    def get(self,request,pk):
        c=ctx(request)
        conv=conv_for(c,pk)
        point=c.query_params.get("before")
        if point:
            point=serializers.UUIDField().run_validation(point)
        messages,cursor=recent_messages(conv,point)
        thread=inbox.InboxThread.objects.filter(company=c.company,conversation=conv).first()
        actions=InboxAction.objects.filter(company=c.company,conversation=conv).order_by("-created_at","-pk")[:150]
        lead=svc.rows(c,m.Lead).filter(source="chat",source_id=conv.pk).order_by("created_at").values_list("pk",flat=True).first()
        return Response({**brief(c,conv,unseen(c).filter(conversation=conv).count()),
            "messages":inbox.messages_json(c.company.pk,messages),"before":cursor,
            "optedOut":inbox.customer_opted_out(conv,thread),"leadId":str(lead) if lead else None,
            "history":[{"id":str(x.pk),"kind":x.kind,"at":x.created_at,"actorId":str(x.actor_id or ""),
                        "previousAssigneeId":x.previous_assignee,"nextAssigneeId":x.next_assignee,
                        "previousState":x.previous_state,"nextState":x.next_state} for x in actions]})


class InboxReadView(APIView):
    @extend_schema(request=InboxReadInput,responses={204:None})
    @transaction.atomic
    def post(self,request,pk):
        c=ctx(request)
        conv=conv_for(c,pk,lock=True)
        message=m.Message.objects.filter(company=c.company,conversation=conv,pk=prepare(InboxReadInput,c.data)["through"]).first()
        if not message:
            raise NotFound()
        read=InboxRead.objects.filter(company=c.company,conversation=conv,user=c.user).first()
        if not read or message.created_at>read.read_at:
            InboxRead.objects.update_or_create(company=c.company,conversation=conv,user=c.user,defaults={"read_at":message.created_at})
        return Response(status=204)


class InboxReply(APIView):
    parser_classes=(JSONParser,FormParser,MultiPartParser)

    @extend_schema(request=InboxReplyInput,responses={200:OpenApiTypes.OBJECT,201:OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self,request,pk):
        c=ctx(request)
        conv=conv_for(c,pk,lock=True)
        if hasattr(c.data,"getlist"):
            data={k:c.data.get(k) for k in c.data.keys() if k!="attachments"}
            data["attachments"]=c.FILES.getlist("attachments")
        else:
            data=c.data
        draft=prepare(InboxReplyInput,data)
        msg,created=inbox.staff_reply(c,conv,draft["idempotencyKey"],draft["body"],draft.get("attachments",[]))
        return Response(inbox.message_json(msg),status=201 if created else 200)


class InboxActionsView(APIView):
    @extend_schema(request=InboxActionInput,responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self,request,pk):
        c=ctx(request)
        conv=conv_for(c,pk,lock=True)
        data=prepare(InboxActionInput,c.data)
        if data["action"]=="assign" and c.member.role=="staff":
            raise PermissionDenied("Назначение новых обращений доступно администратору.")
        inbox.change_conversation(c,conv,data["action"],assignee_id=data.get("assigneeId"))
        return Response({"id":str(conv.pk),"state":conv.state,"assigneeId":str(conv.assignee_id) if conv.assignee_id else None})


class InboxLeadView(APIView):
    @extend_schema(request=InboxLeadInput,responses={200:OpenApiTypes.OBJECT,201:OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self,request,pk):
        c=ctx(request)
        # Same lock order as normalized ingress: company then conversation.
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        conv=conv_for(c,pk,lock=True)
        data=prepare(InboxLeadInput,c.data)
        lead,created=inbox.lead_from_conversation(c,conv,data["title"])
        return Response({"id":str(lead.pk),"number":lead.number},status=201 if created else 200)


@extend_schema(responses=OpenApiTypes.OBJECT)
class InboxAssignees(APIView):
    def get(self,request):
        c=ctx(request)
        members=m.Membership.objects.filter(company=c.company,disabled_at__isnull=True,
            removed_at__isnull=True,user__is_active=True,role__in=("owner","admin","staff")).select_related("user").order_by("created_at","id")[:250]
        return Response({"items":[{"id":str(r.user_id),"name":r.display_name or r.user.get_full_name() or f"Сотрудник {r.user_id}"} for r in members]})


@extend_schema(responses={(200,"application/octet-stream"):OpenApiTypes.BINARY})
class InboxFileView(APIView):
    def get(self,request,pk,file_id):
        c=ctx(request)
        conv=conv_for(c,pk)
        f=InboxFile.objects.filter(company=c.company,pk=file_id,message__company=c.company,message__conversation=conv).first()
        if f is None:
            raise NotFound()
        return inbox.attachment_response(f)
