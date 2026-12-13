"""Optional preview/confirm API for new services only. Never serve uploaded files."""
from datetime import timedelta

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import OpenApiTypes, extend_schema, extend_schema_field
from rest_framework import serializers
from rest_framework.exceptions import AuthenticationFailed, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from . import business_service_import as jobs, business_service_xlsx as xlsx, models as m, services as s
from .business_knowledge import MappingUpload, ctx_for, validated
from .business_knowledge_models import IMPORT_STATES


@extend_schema_field(OpenApiTypes.BINARY)
class ServiceTableField(serializers.FileField):
    """This endpoint accepts multipart bytes, never a remote file URI."""


class SingleUpload:
    def to_internal_value(self, data):
        if set(data) - set(self.fields) or any(len(data.getlist(key)) != 1 for key in data):
            raise ValidationError("Передайте один файл и одно значение каждого параметра.")
        return super().to_internal_value(data)


class ServiceColumnsInput(SingleUpload, serializers.Serializer):
    file = ServiceTableField(help_text="Простой XLSX до 1 МиБ, один видимый лист, только значения, формат Общий.")


class ServiceColumnsOutput(serializers.Serializer):
    columns = serializers.ListField(child=serializers.CharField(max_length=2000), min_length=2, max_length=40)
    count = serializers.IntegerField(min_value=2, max_value=40)


class ServicePreviewInput(SingleUpload, MappingUpload):
    file = ServiceTableField(help_text="CSV UTF-8 или простой XLSX до 1 МиБ: один лист, только значения без формул.")
    requestId = serializers.UUIDField()


class ServiceConfirmInput(ServicePreviewInput):
    previewToken = serializers.CharField(max_length=512)
    confirm = serializers.BooleanField()

    def validate_confirm(self, value):
        if not value:
            raise ValidationError("Подтвердите добавление новых услуг.")
        return value


class ServicePreviewItem(serializers.Serializer):
    row = serializers.IntegerField(min_value=2, max_value=301)
    name = serializers.CharField(max_length=120)
    priceMin = serializers.IntegerField(min_value=0, help_text="Цена в сотых долях указанной валюты.")
    durationMin = serializers.IntegerField(allow_null=True, min_value=1, max_value=1440)


class ServicePreviewOutput(serializers.Serializer):
    previewToken = serializers.CharField()
    currency = serializers.CharField()
    count = serializers.IntegerField(min_value=1, max_value=300)
    items = ServicePreviewItem(many=True)
    expiresAt = serializers.DateTimeField()


class ServiceImportOutput(serializers.Serializer):
    id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=list(zip(
        IMPORT_STATES, ("В очереди", "Услуги добавлены", "Ничего не добавлено", "Срок истёк", "Отменено"), strict=True)))
    currency = serializers.CharField()
    count = serializers.IntegerField(min_value=1, max_value=300)
    createdCount = serializers.IntegerField(min_value=0, max_value=300)
    createdAt = serializers.DateTimeField()
    expiresAt = serializers.DateTimeField()
    completedAt = serializers.DateTimeField(allow_null=True)
    errorCode = serializers.CharField(allow_blank=True)


class ServiceImportList(serializers.Serializer):
    items = ServiceImportOutput(many=True)


def public(row):
    status = jobs.state(row)
    return {"id": str(row.pk), "status": status, "currency": row.currency, "count": row.row_count,
            "createdCount": row.row_count if status == "ready" else 0, "createdAt": row.created_at,
            "expiresAt": row.expires_at, "completedAt": row.completed_at,
            "errorCode": "expired" if status == "expired" else row.error_code}


def authorized(request, *, lock=False):
    ctx = ctx_for(request, edit=True)
    jobs.private_storage()
    ctx.company, ctx.member = jobs.author(ctx.company.pk, ctx.user.pk, ctx.member.pk, lock=lock)
    if lock and not m.AccessSession.objects.select_for_update().filter(
            pk=request.auth.pk, user_id=ctx.user.pk, revoked_at=None, expires_at__gt=timezone.now()).exists():
        raise AuthenticationFailed("Сессия завершена. Войдите снова.")
    return ctx


class ServiceImportView(APIView):
    parser_classes = [MultiPartParser]

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        response["X-Content-Type-Options"] = "nosniff"
        return response


class ServiceImportColumns(ServiceImportView):
    @extend_schema(operation_id="service_import_columns", request={"multipart/form-data": ServiceColumnsInput},
                   description="Только заголовки проверенного XLSX: без формул, скрытых данных и форматов цен.",
                   responses=ServiceColumnsOutput)
    def post(self, request):
        authorized(request)
        attrs = validated(ServiceColumnsInput, request.data)
        raw, _ = jobs.read_file(attrs["file"], only_xlsx=True)
        columns = xlsx.rows(raw)[0]
        return Response({"columns": columns, "count": len(columns)})


class ServiceImportPreview(ServiceImportView):
    @extend_schema(operation_id="service_import_preview", request={"multipart/form-data": ServicePreviewInput},
                   responses=ServicePreviewOutput)
    def post(self, request):
        ctx = authorized(request)
        attrs = validated(ServicePreviewInput, request.data)
        return Response(jobs.preview(ctx, *jobs.material(ctx, attrs)))


class ServiceImportCollection(ServiceImportView):
    @extend_schema(operation_id="service_import_confirm", request={"multipart/form-data": ServiceConfirmInput},
                   responses={202: ServiceImportOutput})
    @transaction.atomic
    def post(self, request):
        # Receive and bound the multipart body before locking the company.
        attrs = validated(ServiceConfirmInput, request.data)
        ctx = authorized(request, lock=True)
        row = jobs.submit(ctx, *jobs.material(ctx, attrs), attrs["previewToken"])
        return Response(public(row), status=202)

    @extend_schema(operation_id="service_import_list", responses=ServiceImportList)
    def get(self, request):
        ctx = authorized(request)
        recent = jobs.own(ctx).filter(created_at__gte=timezone.now() - timedelta(days=1))
        return Response({"items": [public(row) for row in recent.order_by("-created_at", "-pk")[:10]]})


class ServiceImportDetail(ServiceImportView):
    @extend_schema(operation_id="service_import_status", responses=ServiceImportOutput)
    def get(self, request, import_id):
        ctx = authorized(request)
        return Response(public(get_object_or_404(jobs.own(ctx), pk=import_id)))

    @extend_schema(operation_id="service_import_cancel", request=None, responses={204: None})
    @transaction.atomic
    def delete(self, request, import_id):
        ctx = authorized(request, lock=True)
        row = get_object_or_404(jobs.own(ctx).select_for_update(), pk=import_id)
        if row.status == "ready":
            raise jobs.ImportConflict("Услуги уже созданы. Отмена не удаляет их.", code="already_imported")
        if row.status == "queued":
            jobs.discard(row, "expired" if jobs.state(row) == "expired" else "cancelled")
            s.audit(ctx, "service.import.discard", row.pk, after={"status": row.status})
        return Response(status=204)
