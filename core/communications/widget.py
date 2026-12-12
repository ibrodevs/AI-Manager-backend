"""Embeddable chat; exact site origins, anonymous capabilities, canonical inbox only."""
import hashlib
import re
from datetime import timedelta
from urllib.parse import urlsplit

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from django.utils.crypto import salted_hmac
from django.utils.http import content_disposition_header
from drf_spectacular.utils import OpenApiTypes, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import APIException, AuthenticationFailed, NotFound, Throttled, ValidationError
from rest_framework.parsers import JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .. import models as m, services
from ..api import context
from ..auth import digest
from ..middleware import set_tenant
from .models_widget import WidgetInstallation, WidgetLocator, WidgetVisitor

O = OpenApiTypes.OBJECT
CONSENT_VERSION = "widget-chat-2026-12"
MAX_BODY = 2_000
MAX_FILE_BYTES = 1024 * 1024
ORIGIN_MAX = 260
TOKEN = re.compile(r"^[a-f0-9]{64}$")
NONCE = re.compile(r"^[a-zA-Z0-9_-]{32,85}$")
FETCH_LIMITS = {"metadata": 60, "session": 10, "history": 42, "messages": 12, "receipt": 25, "finish": 5, "file": 12, "logo": 30}


class WidgetConflict(APIException):
    status_code = 409
    default_code = "widget_conflict"


def site_origin(value):
    if not isinstance(value, str) or len(value) > ORIGIN_MAX or value != value.strip() or any(c.isspace() for c in value):
        raise ValidationError("Укажите точный origin сайта: https://имя-сайта.")
    try:
        parts = urlsplit(value)
        host, port = parts.hostname, parts.port
    except ValueError:
        raise ValidationError("Некорректный origin сайта.") from None
    if (
        not host or not re.fullmatch(r"(?:[a-zA-Z0-9-]+\.)*[a-zA-Z0-9-]+", host)
        or parts.username is not None or parts.password is not None
        or parts.query or parts.fragment or parts.path not in ("", "/")
        or "*" in value or parts.scheme not in ("https", "http")
    ):
        raise ValidationError("Нужен точный origin без пути, логина или шаблона.")
    if parts.scheme == "http" and not (settings.DEBUG and host in ("localhost", "127.0.0.1")):
        raise ValidationError("В рабочем режиме разрешены только HTTPS-сайты.")
    if port == (443 if parts.scheme == "https" else 80):
        port = None
    return f"{parts.scheme}://{host.lower()}" + (f":{port}" if port else "")


class StrictInput(serializers.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, dict) and (set(data) - set(self.fields)):
            raise ValidationError({"fields": "Переданы неизвестные поля."})
        return super().to_internal_value(data)


class SettingsInput(StrictInput):
    enabled = serializers.BooleanField(required=False)
    origins = serializers.ListField(child=serializers.CharField(max_length=ORIGIN_MAX), max_length=12, required=False)
    name = serializers.CharField(max_length=80, required=False)
    greeting = serializers.CharField(max_length=350, required=False)
    primaryColor = serializers.RegexField(r"^#[a-fA-F0-9]{6}$", required=False)
    showLogo = serializers.BooleanField(required=False)
    privacyUrl = serializers.URLField(max_length=360, allow_blank=True, required=False)
    fallbackText = serializers.CharField(max_length=300, allow_blank=True, required=False)

    def validate_origins(self, values):
        return list(dict.fromkeys(site_origin(value) for value in values))

    def validate_privacyUrl(self, value):
        if value and urlsplit(value).scheme != "https":
            raise ValidationError("Используйте публичный HTTPS-адрес политики.")
        return value


class AvailabilityInput(StrictInput):
    active = serializers.BooleanField()


class SessionInput(StrictInput):
    name = serializers.CharField(max_length=80, allow_blank=True, required=False)
    consent = serializers.BooleanField()
    nonce = serializers.RegexField(NONCE)


class MessageInput(StrictInput):
    clientEventId = serializers.UUIDField()
    body = serializers.CharField(allow_blank=True, max_length=MAX_BODY, required=False)
    file = serializers.FileField(required=False, allow_empty_file=False)


class ReceiptInput(StrictInput):
    ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False, max_length=30)


def read_input(kind, request):
    form = kind(data=request.data)
    form.is_valid(raise_exception=True)
    return form.validated_data


def seed_widget(company, public_uuid, origins):
    """Reserved fixture entry point, never called by the public API."""
    approved = list(dict.fromkeys(site_origin(s) for s in origins))
    installation, created = WidgetInstallation.objects.get_or_create(company=company, defaults={
        "public_id": public_uuid, "origins": approved, "enabled": bool(approved), "name": "Чат тестовой компании",
        "fallback_text": "Если нас нет онлайн, оставьте сообщение здесь.",
    })
    if not created and (str(installation.public_id) != str(public_uuid) or installation.origins != approved):
        raise RuntimeError("Existing widget settings not overwritten by fixture seed.")
    locator, _ = WidgetLocator.objects.get_or_create(id=installation.public_id, defaults={"tenant_key": company.pk})
    if locator.tenant_key != company.pk:
        raise RuntimeError("Synthetic widget routing locator collision.")
    return installation


def register_locator(widget):
    locator, _ = WidgetLocator.objects.get_or_create(id=widget.public_id, defaults={"tenant_key": widget.company_id})
    if locator.tenant_key != widget.company_id:
        raise RuntimeError("Widget installation locator mismatch.")


def metadata(widget):
    logo = widget.show_logo and m.CompanyLogo.objects.filter(company_id=widget.company_id).exists()
    return {
        "name": widget.name, "greeting": widget.greeting, "primaryColor": widget.primary_color, "hasLogo": logo,
        "available": bool(widget.operator_until and widget.operator_until > timezone.now()),
        "privacyUrl": widget.privacy_url, "fallbackText": widget.fallback_text,
        "consentVersion": CONSENT_VERSION,
    }


def admin_data(widget):
    return {**metadata(widget), "id": str(widget.public_id), "enabled": widget.enabled, "origins": widget.origins,
            "operatorUntil": widget.operator_until, "showLogo": widget.show_logo}


class Settings(APIView):
    @extend_schema(operation_id="communications_widget_settings", responses=O)
    @transaction.atomic
    def get(self, request):
        c = context(request)
        services.demand(c, "edit_ops")
        row = WidgetInstallation.objects.filter(company=c.company).first()
        if row is None:
            return Response({"id": None, "name": "Чат с компанией", "greeting": "Здравствуйте! Чем можем помочь?",
                             "enabled": False, "origins": [], "primaryColor": "#2458ae", "showLogo": False,
                             "hasLogo": False, "available": False, "privacyUrl": "", "fallbackText": "", "operatorUntil": None})
        return Response(admin_data(row))

    @extend_schema(operation_id="communications_widget_settings_update", request=SettingsInput, responses=O)
    @transaction.atomic
    def patch(self, request):
        c = context(request)
        services.demand(c, "owner")
        company = m.Company.objects.select_for_update().get(pk=c.company.pk)
        val = read_input(SettingsInput, request)
        row, _ = WidgetInstallation.objects.get_or_create(company=company)
        original_origins = set(row.origins)
        names = {"primaryColor":"primary_color", "showLogo":"show_logo", "privacyUrl":"privacy_url", "fallbackText":"fallback_text"}
        for field, value in val.items():
            setattr(row, names.get(field, field), value)
        if row.enabled and not row.origins:
            raise ValidationError("Добавьте хотя бы один точный origin.")
        row.save()
        register_locator(row)
        if not row.enabled or original_origins - set(row.origins):
            sessions = WidgetVisitor.objects.filter(company=company, installation=row, revoked_at__isnull=True)
            if row.enabled:
                sessions = sessions.exclude(origin__in=row.origins)
            sessions.update(revoked_at=timezone.now())
        services.audit(c, "widget.settings", row.pk, after={"enabled": row.enabled, "origins_count": len(row.origins)})
        return Response(admin_data(row))


class Availability(APIView):
    @extend_schema(operation_id="communications_widget_availability", request=AvailabilityInput, responses=O)
    @transaction.atomic
    def post(self, request):
        c = context(request)
        services.demand(c, "edit_ops")
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        data = read_input(AvailabilityInput, request)
        row = WidgetInstallation.objects.filter(company=c.company, enabled=True).first()
        if row is None:
            raise NotFound("Виджет не включён.")
        row.operator_until = timezone.now() + timedelta(minutes=20) if data["active"] else None
        row.save(update_fields=["operator_until"])
        services.audit(c, "widget.availability", row.pk, after={"active": data["active"]})
        return Response(admin_data(row))


def scope(request, public_id):
    exact = request.headers.get("Origin", "")
    try:
        origin = site_origin(exact)
    except ValidationError:
        raise NotFound() from None
    if exact != origin:
        raise NotFound()
    locator = WidgetLocator.objects.filter(pk=public_id).first()
    if locator is None:
        raise NotFound()
    set_tenant(locator.tenant_key)
    row = WidgetInstallation.objects.select_related("company").filter(
        company_id=locator.tenant_key, public_id=public_id, enabled=True, company__archived_at__isnull=True,
    ).exclude(company__status__in=("closed", "suspended")).first()
    if row is None or origin not in row.origins:
        raise NotFound()
    request.widget_origin = origin
    return row, origin


def rate(widget, scope_key, action, multiplier=1):
    key = hashlib.sha256(f"{widget.public_id}:{scope_key}:{action}".encode()).hexdigest()
    name = "public-widget-rate:" + key
    try:
        n = 1 if cache.add(name, 1, timeout=60) else cache.incr(name)
    except Exception:
        raise APIException("Сервис чата временно недоступен.") from None
    if n > FETCH_LIMITS[action] * multiplier:
        raise Throttled(wait=60)


def visitor(request, widget, origin, action, *, lock=False, charge=True):
    auth = request.headers.get("Authorization", "")
    prefix, _, value = auth.partition(" ")
    if prefix != "Widget" or not TOKEN.fullmatch(value):
        raise AuthenticationFailed("Сеанс чата истёк.")
    qs = WidgetVisitor.objects.filter(
        company_id=widget.company_id, installation=widget, origin=origin,
        capability_hash=digest(value), revoked_at__isnull=True, expires_at__gt=timezone.now(),
    )
    if lock:
        qs = qs.select_for_update()
    found = qs.first()
    if found is None:
        raise AuthenticationFailed("Сеанс чата истёк.")
    if charge:
        rate(widget, str(found.pk), action)
    return found


def limited_read(request):
    try:
        raw = request.query_params.get("after")
        value = serializers.UUIDField().run_validation(raw) if raw else None
    except ValidationError:
        raise ValidationError("Недопустимый курсор истории.") from None
    return str(value) if value else None


class PublicBase(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    parser_classes = (JSONParser, MultiPartParser)

    def get_authenticate_header(self, request):
        return "Widget"

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if getattr(request, "widget_origin", None):
            response["X-Widget-Origin"] = request.widget_origin
        response["Cache-Control"] = "private, no-store"
        return response

    def checked(self, request, public_id, action, *, require_visitor=False, lock=False):
        widget, origin = scope(request, public_id)
        rate(widget, origin, action, multiplier=5 if action == "session" else 100)
        session = visitor(request, widget, origin, action) if require_visitor else None
        if lock:
            # Invalid or throttled credentials do not acquire the company lock.
            # Revalidate under the same company -> visitor order as canonical Inbox.
            m.Company.objects.select_for_update().get(pk=widget.company_id)
            widget, origin = scope(request, public_id)
            if require_visitor:
                session = visitor(request, widget, origin, action, lock=True, charge=False)
        return widget, origin, session


class PublicMetadata(PublicBase):
    @extend_schema(operation_id="communications_widget_public_metadata", responses=O)
    @transaction.atomic
    def get(self, request, public_id):
        widget, _, _ = self.checked(request, public_id, "metadata")
        return Response(metadata(widget))


class PublicSession(PublicBase):
    @extend_schema(operation_id="communications_widget_public_session", request=SessionInput, responses={201: O})
    @transaction.atomic
    def post(self, request, public_id):
        widget, origin, _ = self.checked(request, public_id, "session", lock=True)
        data = read_input(SessionInput, request)
        if not data["consent"]:
            raise ValidationError("Примите условия обработки сообщений перед началом чата.")
        # Retry-safe capability. The client creates a 256-bit random nonce. Server
        # secret keys it, never storing or returning the nonce itself.
        token = salted_hmac("public-widget-capability-v1", f"{widget.public_id}:{origin}:{data['nonce']}", algorithm="sha256").hexdigest()
        key = digest(token)
        now = timezone.now()
        row = WidgetVisitor.objects.filter(company=widget.company, installation=widget, origin=origin, capability_hash=key).first()
        if row is not None:
            if row.revoked_at or row.expires_at <= now:
                raise WidgetConflict("Начните новый сеанс чата.")
            return Response({"token": token, "expiresAt": row.expires_at}, status=201)
        from .inbox import start_thread
        thread = start_thread(widget.company_id, "widget", "browser:" + key)
        if data.get("name") and thread.contact_id is None:
            thread.contact = m.Contact.objects.create(company=widget.company, name=data["name"], channels=["widget"])
            thread.save(update_fields=["contact"])
        row = WidgetVisitor.objects.create(company=widget.company, installation=widget, conversation=thread, origin=origin,
                                           capability_hash=key, consent_version=CONSENT_VERSION, consented_at=now, expires_at=now+timedelta(days=7))
        return Response({"token": token, "expiresAt": row.expires_at}, status=201)


class PublicHistory(PublicBase):
    @extend_schema(operation_id="communications_widget_public_history", responses=O)
    @transaction.atomic
    def get(self, request, public_id):
        widget, _, row = self.checked(request, public_id, "history", require_visitor=True)
        from .inbox import widget_transcript
        output = widget_transcript(widget.company_id, row.conversation_id, after=limited_read(request), limit=50)
        return Response({**output, "closed": row.conversation.state == "closed"})


class PublicMessage(PublicBase):
    @extend_schema(operation_id="communications_widget_public_message", request=MessageInput, responses={201:O})
    @transaction.atomic
    def post(self, request, public_id):
        widget, _, row = self.checked(request, public_id, "messages", require_visitor=True, lock=True)
        if row.conversation.state == "closed":
            raise WidgetConflict("Этот диалог закрыт. Начните новый чат.")
        data = read_input(MessageInput, request)
        upload = data.get("file")
        if upload and upload.size > MAX_FILE_BYTES:
            raise ValidationError("Размер файла не должен превышать 1 МБ.")
        body = data.get("body", "").strip()
        if not body and not upload:
            raise ValidationError("Напишите сообщение или приложите файл.")
        from .inbox import ingest
        _, message, created = ingest(widget.company_id, "widget", row.conversation.external_id, str(data["clientEventId"]),
                                     body, contact_id=row.conversation.contact_id, attachments=[upload] if upload else [])
        return Response({"id": str(message.pk), "stored": True}, status=201 if created else 200)


class PublicReceipt(PublicBase):
    @extend_schema(operation_id="communications_widget_public_receipt", request=ReceiptInput, responses=O)
    @transaction.atomic
    def post(self, request, public_id):
        widget, _, row = self.checked(request, public_id, "receipt", require_visitor=True, lock=True)
        from .inbox import widget_ack
        data = read_input(ReceiptInput, request)
        count = widget_ack(widget.company_id, row.conversation_id, [str(i) for i in set(data["ids"])])
        return Response({"acknowledged": count})


class PublicFinish(PublicBase):
    @extend_schema(operation_id="communications_widget_public_finish", request=None, responses={204:None})
    @transaction.atomic
    def post(self, request, public_id):
        _, _, row = self.checked(request, public_id, "finish", require_visitor=True, lock=True)
        row.revoked_at = timezone.now()
        row.save(update_fields=["revoked_at"])
        return Response(status=204)


class PublicFile(PublicBase):
    @extend_schema(operation_id="communications_widget_public_file", responses={(200,"application/octet-stream"):OpenApiTypes.BINARY})
    @transaction.atomic
    def get(self, request, public_id, obj):
        widget, _, row = self.checked(request, public_id, "file", require_visitor=True)
        from .inbox import widget_file
        record = widget_file(widget.company_id, row.conversation_id, obj)
        resp = HttpResponse(bytes(record.content), content_type="application/octet-stream")
        resp["Content-Disposition"] = content_disposition_header(True, record.name)
        resp["X-Content-Type-Options"] = "nosniff"
        resp["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return resp


class PublicLogo(PublicBase):
    @extend_schema(operation_id="communications_widget_public_logo", responses={(200,"image/png"):OpenApiTypes.BINARY})
    @transaction.atomic
    def get(self, request, public_id):
        widget, _, _ = self.checked(request, public_id, "logo")
        row = m.CompanyLogo.objects.filter(company_id=widget.company_id).first() if widget.show_logo else None
        if row is None:
            raise NotFound()
        resp = HttpResponse(bytes(row.content), content_type="image/png")
        resp["X-Content-Type-Options"] = "nosniff"
        resp["Content-Security-Policy"] = "default-src 'none'; sandbox"
        return resp
