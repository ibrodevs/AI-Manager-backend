from django.db import transaction
from django.http import HttpResponse
from django.utils.http import content_disposition_header
from drf_spectacular.utils import OpenApiParameter, OpenApiTypes, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from core.api import context
from core.services import audit, demand
from .analytics import report
from .analytics_exports import CSV_MIME, XLSX_MIME, csv_bytes, write_xlsx

filters = [
    OpenApiParameter("from", OpenApiTypes.DATE, description="Local start date, inclusive."),
    OpenApiParameter("to", OpenApiTypes.DATE, description="Local end date, inclusive."),
    OpenApiParameter("branch", OpenApiTypes.UUID, description="Optional tenant branch."),
    OpenApiParameter("employee", OpenApiTypes.UUID, description="Optional tenant membership ID."),
]

class AnalyticsFiltersOutput(serializers.Serializer):
    to = serializers.DateField()
    # "from" is a Python keyword, but it is the JSON API field.
    def get_fields(self):
        return {"from": serializers.DateField(), **super().get_fields()}
    branch = serializers.UUIDField(allow_null=True)
    employee = serializers.UUIDField(allow_null=True)


class AnalyticsValue(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    value = serializers.JSONField(allow_null=True, help_text="Observed number or text; null if evidence is insufficient.")
    unit = serializers.CharField()
    detail = serializers.CharField()
    empty = serializers.CharField()


class AnalyticsSectionOutput(serializers.Serializer):
    key = serializers.CharField()
    label = serializers.CharField()
    rows = AnalyticsValue(many=True)


class AnalyticsOptionOutput(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    active = serializers.BooleanField(required=False)


class AnalyticsDailyOutput(serializers.Serializer):
    day = serializers.DateField()
    calls = serializers.IntegerField(min_value=0)
    leads = serializers.IntegerField(min_value=0)
    chats = serializers.IntegerField(min_value=0)


class TenantAnalyticsReportOutput(serializers.Serializer):
    filters = AnalyticsFiltersOutput()
    timezone = serializers.CharField()
    branches = AnalyticsOptionOutput(many=True)
    employees = AnalyticsOptionOutput(many=True)
    sections = AnalyticsSectionOutput(many=True)
    trend = AnalyticsDailyOutput(many=True)
    unavailable = serializers.CharField()
    grains = serializers.ListField(child=serializers.CharField())


class AnalyticsView(APIView):
    @extend_schema(operation_id="platform5_tenant_analytics",parameters=filters,responses=TenantAnalyticsReportOutput)
    @transaction.atomic
    def get(self,request):
        c=context(request)
        demand(c,"edit_ops")
        return Response(report(c,request.query_params), headers={"Cache-Control":"private, no-store"})


class AnalyticsExport(APIView):
    @extend_schema(operation_id="platform5_tenant_analytics_export",parameters=filters+[
        OpenApiParameter("fileType",str,required=True,enum=["csv","xlsx"]),
    ],responses={(200,"text/csv"):OpenApiTypes.BINARY,(200,XLSX_MIME):OpenApiTypes.BINARY})
    @transaction.atomic
    def get(self,request):
        c=context(request)
        demand(c,"edit_ops")
        file_type=request.query_params.get("fileType")
        if file_type not in ("csv","xlsx"):
            raise ValidationError("Выберите CSV или XLSX.")
        data=report(c,request.query_params)
        output=csv_bytes(data) if file_type=="csv" else write_xlsx(data)
        audit(c,"analytics.export",c.company.pk,after={"format":file_type,**data["filters"]})
        resp=HttpResponse(output,content_type=CSV_MIME if file_type=="csv" else XLSX_MIME)
        resp["Content-Disposition"]=content_disposition_header(True,"all-manager-analytics."+file_type)
        resp["Cache-Control"]="private, no-store"
        resp["X-Content-Type-Options"]="nosniff"
        return resp
