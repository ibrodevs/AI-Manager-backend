from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import models as m
from ..organization import StrictSerializer, owner_context, prepare
from ..services import audit
from .models_delivery import CommunicationsWorkerHeartbeat, DeliveryJob, DeliveryTransition, NotificationRule
from .notifications import CHANNELS, EVENTS, EVENT_CHOICES, ROLES, active_members, disabled_account


def channels(value):
    if len(value) != len(set(value)):
        raise ValidationError("Канал не может повторяться.")


class MemberSetting(StrictSerializer):
    event = serializers.ChoiceField(choices=EVENT_CHOICES)
    channels = serializers.ListField(child=serializers.ChoiceField(choices=CHANNELS), max_length=5, validators=[channels])


class RuleSetting(MemberSetting):
    enabled = serializers.BooleanField()
    roles = serializers.ListField(child=serializers.ChoiceField(choices=ROLES),max_length=4)
    recipients = serializers.ListField(child=serializers.IntegerField(min_value=1),max_length=100)
    title = serializers.CharField(max_length=160)
    body = serializers.CharField(max_length=1000)


class FeedItem(serializers.Serializer):
    id = serializers.UUIDField()
    event = serializers.CharField()
    title = serializers.CharField()
    body = serializers.CharField()
    href = serializers.CharField()
    createdAt = serializers.DateTimeField()
    readAt = serializers.DateTimeField(allow_null=True)


class HistoryState(serializers.Serializer):
    eventId = serializers.UUIDField()
    event = serializers.CharField()
    channel = serializers.CharField()
    status = serializers.CharField()
    attempts = serializers.IntegerField()
    resultCode = serializers.CharField()
    updatedAt = serializers.DateTimeField()
    transitions = serializers.ListField(child=serializers.DictField())


class SettingsState(serializers.Serializer):
    events = serializers.ListField(child=serializers.DictField())
    channels = serializers.DictField()
    rules = serializers.ListField(child=serializers.DictField())
    recipients = serializers.ListField(child=serializers.DictField())
    canManage = serializers.BooleanField()
    accountOptOut = serializers.BooleanField()


class SeenInput(StrictSerializer):
    ids = serializers.ListField(child=serializers.UUIDField(),min_length=1,max_length=100)


class WorkerState(serializers.Serializer):
    state = serializers.CharField()
    checkedAt = serializers.DateTimeField(allow_null=True)


def settings_output(ctx):
    entries = {p.kind:p.channels for p in m.Preference.objects.filter(company=ctx.company,user=ctx.user)}
    can_manage = ctx.member.role=="owner"
    own = [{"event":k,"label":v[0],"channels": ["in_app" if c=="app" else c for c in entries.get(k,["in_app"])]} for k,v in EVENTS.items()]
    rows = []
    members = []
    if can_manage:
        existing = {r.event:r for r in NotificationRule.objects.filter(company=ctx.company)}
        for event,(title,body,_) in EVENTS.items():
            rule = existing.get(event)
            rows.append({"event":event,"title":rule.title if rule else title, "body":rule.body if rule else body,
                "enabled":rule.enabled if rule else True, "roles":rule.roles if rule else ["owner","admin"],
                "recipients":rule.recipient_ids if rule else [],"channels":rule.channels if rule else ["in_app"]})
        members = [{"id":member.user_id,"label":member.display_name or member.user.get_full_name() or f"Сотрудник {member.user_id}","role":member.role}
                   for member in active_members(ctx.company.pk).select_related("user").order_by("user_id")[:150]]
    return {"events":own,"canManage":can_manage,"rules":rows,"recipients":members,"accountOptOut":disabled_account(ctx.member),
            "channels":{c:"local" if c=="in_app" else "provider_unconfigured" for c in CHANNELS}}


class NotificationFeedView(APIView):
    @extend_schema(responses=FeedItem(many=True))
    def get(self,request):
        ctx=owner_context(request,owner=False)
        qs=m.Notification.objects.filter(company=ctx.company,user=request.user).order_by("-created_at","-id")[:100]
        return Response([{"id":n.id,"event":n.kind,"title":n.title,"body":n.body,"href":n.href,
                          "createdAt":n.created_at,"readAt":n.read_at} for n in qs])

    @extend_schema(request=SeenInput,responses={204:None})
    @transaction.atomic
    def patch(self,request):
        ctx=owner_context(request,owner=False)
        data=prepare(SeenInput,request.data)
        m.Notification.objects.filter(company=ctx.company,user=request.user,pk__in=data["ids"],read_at=None).update(read_at=timezone.now())
        return Response(status=204)


class NotificationSettingsView(APIView):
    @extend_schema(responses=SettingsState)
    def get(self,request):
        return Response(settings_output(owner_context(request,owner=False)))

    @extend_schema(request=MemberSetting,responses=SettingsState)
    @transaction.atomic
    def put(self,request):
        ctx=owner_context(request,owner=False,lock=True)
        data=prepare(MemberSetting,request.data)
        m.Preference.objects.update_or_create(company=ctx.company,user=request.user,kind=data["event"],defaults={"channels":data["channels"]})
        audit(ctx,"notification.preference",request.user.pk,after={"event":data["event"],"channels":data["channels"]})
        return Response(settings_output(ctx))


class NotificationRulesView(APIView):
    @extend_schema(request=RuleSetting,responses=SettingsState)
    @transaction.atomic
    def put(self,request):
        ctx=owner_context(request,lock=True)
        data=prepare(RuleSetting,request.data)
        recipients = set(data["recipients"])
        if active_members(ctx.company.pk).filter(user_id__in=recipients).count()!=len(recipients):
            raise ValidationError({"recipients":"Получатели должны быть активными сотрудниками компании."})
        NotificationRule.objects.update_or_create(company=ctx.company,event=data["event"],defaults={
            "enabled":data["enabled"],"roles":list(dict.fromkeys(data["roles"])),"recipient_ids":sorted(recipients),
            "channels":data["channels"],"title":data["title"],"body":data["body"],
        })
        audit(ctx,"notification.rule",ctx.company.pk,after={"event":data["event"],"enabled":data["enabled"]})
        return Response(settings_output(ctx))


class NotificationHistoryView(APIView):
    @extend_schema(responses=HistoryState(many=True))
    def get(self,request):
        ctx=owner_context(request,owner=False)
        rows=list(DeliveryJob.objects.filter(company=ctx.company,kind="notification.send",payload__recipient=str(request.user.pk))
            .order_by("-created_at","-id")[:100])
        schedule={}
        entries=DeliveryTransition.objects.filter(company=ctx.company,job_id__in=[row.pk for row in rows]).order_by("created_at","pk")
        for entry in entries:
            schedule.setdefault(entry.job_id,[]).append({"status":entry.status,"detail":entry.detail,"attempt":entry.attempt,"at":entry.created_at})
        return Response([{"eventId":r.pk,"event":r.payload["event"],"channel":r.payload["channel"],"status":r.status,
                          "resultCode":r.result_code,"updatedAt":r.updated_at,"attempts":r.attempts,"transitions":schedule.get(r.pk,[])} for r in rows])


class WorkerHealthView(APIView):
    @extend_schema(responses=WorkerState)
    def get(self,request):
        owner_context(request,owner=False)
        row=CommunicationsWorkerHeartbeat.objects.filter(name="communications").first()
        state="stalled" if not row or row.checked_at < timezone.now()-timedelta(seconds=45) else "degraded" if row.failed_count else "healthy"
        return Response({"state":state,"checkedAt":row.checked_at if row else None})
