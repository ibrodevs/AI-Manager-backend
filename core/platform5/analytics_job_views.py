"""Opt-in background analytics. No public link or automatic transfer."""
from datetime import timedelta

from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.http import content_disposition_header
from drf_spectacular.utils import OpenApiTypes, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.response import Response
from rest_framework.views import APIView

from core import models as m, services as s
from core.api import context
from core.organization import StrictSerializer
from . import analytics_jobs as jobs
from .analytics_exports import CSV_MIME, XLSX_MIME
from .analytics_models import FILE_TYPES, MAX_RESULT, REPORT_STATES
from .analytics_views import AnalyticsFiltersOutput


class AnalyticsJobInput(StrictSerializer):
    requestId = serializers.UUIDField()
    fileType = serializers.ChoiceField(choices=FILE_TYPES)
    to = serializers.DateField(required=False)
    branch = serializers.UUIDField(required=False, allow_null=True)
    employee = serializers.UUIDField(required=False, allow_null=True)

    def get_fields(self):
        return {"from": serializers.DateField(required=False), **super().get_fields()}


class AnalyticsJobOutput(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=REPORT_STATES)
    fileType = serializers.ChoiceField(choices=FILE_TYPES)
    filters = AnalyticsFiltersOutput()
    timezone = serializers.CharField()
    createdAt = serializers.DateTimeField()
    expiresAt = serializers.DateTimeField()
    completedAt = serializers.DateTimeField(allow_null=True)
    size = serializers.IntegerField(min_value=0, max_value=MAX_RESULT)


class AnalyticsJobListOutput(serializers.Serializer):
    items = AnalyticsJobOutput(many=True)


def public(row):
    status = jobs.state(row)
    return {"id": str(row.pk), "status": status, "filters": row.filters, "fileType": row.file_type,
            "timezone": row.timezone, "createdAt": row.created_at, "expiresAt": row.expires_at,
            "completedAt": row.completed_at, "size": row.size if status == "ready" else 0}


def authorized(request, *, lock=False):
    ctx = context(request)
    s.demand(ctx, "edit_ops")
    jobs.require_private_storage()
    fresh = jobs.author(ctx.company.pk, ctx.user.pk, ctx.member.pk, lock=lock)
    ctx.company, ctx.member = fresh.company, fresh.member
    return ctx


class PrivateView(APIView):
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class ReportCollection(PrivateView):
    @extend_schema(operation_id="analytics_jobs_create", request=AnalyticsJobInput, responses={202: AnalyticsJobOutput})
    @transaction.atomic
    def post(self, request):
        form = AnalyticsJobInput(data=request.data)
        form.is_valid(raise_exception=True)
        ctx = authorized(request, lock=True)
        return Response(public(jobs.enqueue_report(ctx, form.validated_data)), status=202)

    @extend_schema(operation_id="analytics_jobs_list", responses=AnalyticsJobListOutput)
    @transaction.atomic
    def get(self, request):
        ctx = authorized(request)
        rows = jobs.own(ctx).defer("sealed_result").filter(
            created_at__gte=timezone.now() - timedelta(days=1)).order_by("-created_at", "-pk")[:10]
        return Response({"items": [public(row) for row in rows]})


class ReportDetail(PrivateView):
    @extend_schema(operation_id="analytics_jobs_status", responses=AnalyticsJobOutput)
    @transaction.atomic
    def get(self, request, report_id):
        ctx = authorized(request)
        row = get_object_or_404(jobs.own(ctx).defer("sealed_result"), pk=report_id)
        return Response(public(row))

    @extend_schema(operation_id="analytics_jobs_cancel", request=None, responses={204: None})
    @transaction.atomic
    def delete(self, request, report_id):
        ctx = authorized(request, lock=True)
        row = get_object_or_404(jobs.own(ctx).select_for_update().defer("sealed_result"), pk=report_id)
        if row.status in jobs.ACTIVE:
            jobs.discard(row, "expired" if jobs.state(row) == "expired" else "cancelled")
            s.audit(ctx, "analytics.export.discard", row.pk, after={"status": row.status})
        return Response(status=204)


class ReportFile(PrivateView):
    http_method_names = ("get", "options")

    @extend_schema(operation_id="analytics_jobs_download", responses={
        (200, "text/csv"): OpenApiTypes.BINARY, (200, XLSX_MIME): OpenApiTypes.BINARY})
    @transaction.atomic
    def get(self, request, report_id):
        # Normal bearer/MFA authentication runs before this view. Require an
        # active session of the same author again at hand-off, not a share URL.
        ctx = authorized(request, lock=True)
        row = get_object_or_404(jobs.own(ctx).select_for_update(), pk=report_id)
        content = jobs.read_result(row)
        session = m.AccessSession.objects.select_for_update().filter(
            pk=request.auth.pk, user_id=row.actor_id, revoked_at=None).first()
        if not session or session.expires_at <= timezone.now():
            raise AuthenticationFailed("Сессия завершена. Войдите снова.")
        if jobs.state(row) != "ready":
            raise jobs.ExportGone()
        s.audit(ctx, "analytics.export.download", row.pk, after={"format": row.file_type, "size": row.size})
        response = HttpResponse(content, content_type=CSV_MIME if row.file_type == "csv" else XLSX_MIME)
        response["Content-Disposition"] = content_disposition_header(True, "all-manager-analytics." + row.file_type)
        response["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return response
