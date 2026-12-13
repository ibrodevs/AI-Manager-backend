"""Backend-owned plan catalog, scoped assignments and non-payment entitlement API."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import models as m
from ..organization import StrictSerializer, owner_context, prepare
from .access import audit_internal, company_directory, company_scope, require_internal
from .plans_guard import ASSISTANT_MODES, CHANNELS, FEATURES, INTEGRATIONS, QUOTA_KEYS, current, is_active, quotas
from .plans_models import CompanyPlanAccess, PlanAccessRevision, PlanDefinition, PlanVersion


PLANS={"start":"Старт","business":"Бизнес","pro":"Профи","corporate":"Корпоративный","institution":"Учреждение"}
CURRENCIES=("KGS","KZT","RUB","USD")
STATES=("draft","published","withdrawn")


class PlanLimits(StrictSerializer):
    users=serializers.IntegerField(min_value=0,max_value=100000,allow_null=True)
    branches=serializers.IntegerField(min_value=0,max_value=100000,allow_null=True)
    numbers=serializers.IntegerField(min_value=0,max_value=100000,allow_null=True)
    lines=serializers.IntegerField(min_value=0,max_value=100000,allow_null=True)
    minutes=serializers.IntegerField(min_value=0,max_value=100000000,allow_null=True)
    dialogs=serializers.IntegerField(min_value=0,max_value=100000000,allow_null=True)
    channels=serializers.ListField(child=serializers.ChoiceField(choices=CHANNELS),max_length=len(CHANNELS))
    assistantModes=serializers.ListField(child=serializers.ChoiceField(choices=ASSISTANT_MODES),max_length=len(ASSISTANT_MODES))
    integrations=serializers.ListField(child=serializers.ChoiceField(choices=INTEGRATIONS),max_length=len(INTEGRATIONS))
    features=serializers.ListField(child=serializers.ChoiceField(choices=FEATURES),max_length=len(FEATURES))
    audioRetentionDays=serializers.IntegerField(min_value=0,max_value=3650,allow_null=True)
    apiAccess=serializers.BooleanField()

    def validate(self,data):
        for key in ("channels","assistantModes","integrations","features"):
            if len(data[key])!=len(set(data[key])):
                raise ValidationError({key:"Повторяющиеся значения недопустимы."})
            data[key]=sorted(data[key])
        return data


class PlanVersionInput(StrictSerializer):
    code=serializers.ChoiceField(choices=tuple(PLANS))
    label=serializers.CharField(max_length=100)
    description=serializers.CharField(max_length=500,required=False,allow_blank=True,default="")
    limits=PlanLimits()
    priceMinor=serializers.IntegerField(min_value=0,max_value=1000000000,allow_null=True,default=None)
    currency=serializers.ChoiceField(choices=CURRENCIES,allow_null=True,default=None)
    state=serializers.ChoiceField(choices=STATES)
    reason=serializers.CharField(min_length=8,max_length=150)
    expectedVersion=serializers.IntegerField(min_value=0)

    def validate(self,data):
        if (data["priceMinor"] is None)!=(data["currency"] is None):
            raise ValidationError({"currency":"Укажите валюту вместе с подтверждённой ценой."})
        return data


class PlanCatalogItem(serializers.Serializer):
    code=serializers.CharField()
    label=serializers.CharField()
    description=serializers.CharField()
    version=serializers.IntegerField()
    priceMinor=serializers.IntegerField(allow_null=True)
    currency=serializers.CharField(allow_null=True)


class PlanVersionOutput(PlanCatalogItem):
    id=serializers.UUIDField()
    limits=PlanLimits()
    state=serializers.CharField()
    createdAt=serializers.DateTimeField()


class PlanCompanyDirectoryItem(serializers.Serializer):
    id=serializers.UUIDField()
    name=serializers.CharField()
    status=serializers.CharField()


class PlanAccessInput(StrictSerializer):
    versionId=serializers.UUIDField(required=False)
    expectedRevision=serializers.IntegerField(min_value=0)
    active=serializers.BooleanField()
    startsAt=serializers.DateTimeField(required=False)
    endsAt=serializers.DateTimeField(required=False)
    reason=serializers.CharField(min_length=8,max_length=150)


class PlanAccessOutput(serializers.Serializer):
    assigned=serializers.BooleanField()
    active=serializers.BooleanField(allow_null=True)
    configuredActive=serializers.BooleanField(allow_null=True)
    revision=serializers.IntegerField()
    plan=PlanVersionOutput(allow_null=True)
    startsAt=serializers.DateTimeField(allow_null=True)
    endsAt=serializers.DateTimeField(allow_null=True)
    usage=serializers.DictField()
    history=serializers.ListField(child=serializers.DictField())


def item(v, *, private=False):
    row=dict(code=v.plan.code,label=v.label,description=v.description,
             version=v.version,priceMinor=v.price_minor,currency=v.currency or None)
    if private:
        row.update(id=v.pk,limits=v.limits,state=v.state,createdAt=v.created_at)
    return row


def access_output(company, *, history=False):
    access=current(company.pk)
    details=[]
    if history and access:
        logs=PlanAccessRevision.objects.filter(company=company).select_related("version","version__plan").order_by("-revision")[:100]
        details=[{"revision":r.revision,"active":r.active,"reason":r.reason,"createdAt":r.created_at,
                  "code":r.version.plan.code,"version":r.version.version} for r in logs]
    return {"assigned":bool(access),"active":is_active(access) if access else None,
            "configuredActive":access.active if access else None,
            "revision":access.revision if access else 0,"plan":item(access.version,private=True) if access else None,
            "startsAt":access.starts_at if access else None,"endsAt":access.ends_at if access else None,
            "usage":quotas(company.pk,access),"history":details}


class PublicCatalog(APIView):
    permission_classes=[AllowAny]
    authentication_classes=[]

    @extend_schema(responses=PlanCatalogItem(many=True),tags=["Plans"])
    def get(self,request):
        latest={}
        for v in PlanVersion.objects.select_related("plan").exclude(state="draft").order_by("plan__code","-version").iterator():
            if v.plan.code not in latest:
                latest[v.plan.code]=v
        return Response([item(latest[code]) for code in PLANS if code in latest and latest[code].state=="published"])


class Catalog(APIView):
    @extend_schema(responses=PlanVersionOutput(many=True),tags=["Plans"])
    def get(self,request):
        require_internal(request,"plans.manage",target_type="catalog",target_id="plans")
        rows=PlanVersion.objects.select_related("plan").order_by("plan__code","-version")[:100]
        return Response([item(v,private=True) for v in rows])

    @extend_schema(request=PlanVersionInput,responses={201:PlanVersionOutput},tags=["Plans"])
    @transaction.atomic
    def post(self,request):
        data=prepare(PlanVersionInput,request.data)
        actor=require_internal(request,"plans.manage",reason=data["reason"],target_type="plan",target_id=data["code"],sensitive=True)
        plan,_=PlanDefinition.objects.get_or_create(code=data["code"])
        PlanDefinition.objects.select_for_update().get(pk=plan.pk)
        latest=PlanVersion.objects.filter(plan=plan).order_by("-version").first()
        number=latest.version if latest else 0
        if data["expectedVersion"]!=number:
            return Response({"code":"plan_version_conflict","detail":"Каталог обновился. Загрузите новую версию."},status=409)
        record=PlanVersion.objects.create(plan=plan,version=number+1,label=data["label"],description=data["description"],
            limits=data["limits"],price_minor=data["priceMinor"],currency=data["currency"] or "",
            state=data["state"],author=actor)
        audit_internal(actor,"plans.version.create",target_type="plan",target_id=plan.pk,reason=data["reason"],
                       metadata={"version":record.version,"state":record.state,"code":plan.code})
        return Response(item(record,private=True),status=201)


class Companies(APIView):
    @extend_schema(responses=PlanCompanyDirectoryItem(many=True),tags=["Plans"])
    def get(self,request):
        require_internal(request,"plans.manage",target_type="company_directory",target_id="plans")
        term=str(request.query_params.get("search","")).strip()[:100]
        with company_directory():
            rows=list(m.Company.objects.filter(archived_at=None,name__icontains=term).exclude(status="closed")
                      .order_by("name","id").values("id","name","status")[:100])
        return Response(rows)


class Assignment(APIView):
    @extend_schema(responses=PlanAccessOutput,tags=["Plans"])
    def get(self,request,company_id):
        actor=require_internal(request,"plans.manage",target_type="company",target_id=company_id)
        with company_scope(company_id):
            company=m.Company.objects.filter(pk=company_id,archived_at=None).exclude(status="closed").first()
            if not company: raise NotFound()
            output=access_output(company,history=True)
        audit_internal(actor,"plans.assignment.read",target_type="company",target_id=company_id,reason="read_only_plan_configuration")
        return Response(output)

    @extend_schema(request=PlanAccessInput,responses=PlanAccessOutput,tags=["Plans"])
    @transaction.atomic
    def put(self,request,company_id):
        data=prepare(PlanAccessInput,request.data)
        actor=require_internal(request,"plans.manage",reason=data["reason"],target_type="company",target_id=company_id,sensitive=True)
        with company_scope(company_id):
            company=m.Company.objects.select_for_update().filter(pk=company_id,archived_at=None).exclude(status="closed").first()
            if not company: raise NotFound()
            row=current(company_id)
            count=row.revision if row else 0
            if count!=data["expectedRevision"]:
                return Response({"code":"plan_assignment_conflict","detail":"Назначение уже изменилось. Обновите данные."},status=409)
            version_id=data.get("versionId",row.version_id if row else None)
            version=PlanVersion.objects.select_related("plan").filter(pk=version_id).exclude(state="withdrawn").first()
            if not version: raise ValidationError({"versionId":"Выберите действительную сохранённую версию."})
            now=timezone.now()
            start=data.get("startsAt",row.starts_at if row else now)
            end=data.get("endsAt",row.ends_at if row else start+timedelta(days=30))
            if end<=start or end-start>timedelta(days=730):
                raise ValidationError({"endsAt":"Период должен быть положительным, не более 730 суток."})
            old=(row.version_id,row.active,row.starts_at,row.ends_at) if row else None
            new=(version.pk,data["active"],start,end)
            if old!=new:
                values={"version":version,"active":data["active"],"starts_at":start,"ends_at":end,"revision":count+1}
                CompanyPlanAccess.objects.update_or_create(company=company,defaults=values)
                PlanAccessRevision.objects.create(company=company,actor=actor,reason=data["reason"],**values)
                audit_internal(actor,"plans.assignment.change",target_type="company",target_id=company_id,reason=data["reason"],
                               metadata={"revision":count+1,"plan":version.plan.code,"version":version.version,"active":data["active"]})
            output=access_output(company,history=True)
        return Response(output)


class CurrentPlan(APIView):
    @extend_schema(responses=PlanAccessOutput,tags=["Plans"])
    def get(self,request):
        ctx=owner_context(request,owner=False)
        if ctx.member.role not in ("owner","accountant"):
            raise PermissionDenied("Тариф компании доступен собственнику и бухгалтеру.")
        return Response(access_output(ctx.company))
