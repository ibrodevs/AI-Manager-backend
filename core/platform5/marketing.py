"""Public enquiry intake; no outbound queue, and no anonymous read access."""
import os
from io import BytesIO
from urllib.parse import parse_qs, urlsplit

from django.db import transaction
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.pagination import CursorPagination
from rest_framework.parsers import JSONParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from .access import audit_internal, require_internal
from .marketing_models import PublicRequest

SOURCE_KIND = {"home": "sales", "contacts": "sales", "pricing": "sales", "demo": "demo", "business": "business"}
UTM_KEYS = ("utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id")


def notice_version():
    # Default disabled. A release owner explicitly enables the form only after
    # approving its processing notice; synthetic settings are not public approval.
    if os.environ.get("MARKETING_REQUESTS_ENABLED") != "1":
        return ""
    version = os.environ.get("MARKETING_NOTICE_VERSION", "")
    return version if 0 < len(version) <= 40 and version.isascii() and all(x.isalnum() or x in "-._" for x in version) else ""


class IntakeState(serializers.Serializer):
    enabled = serializers.BooleanField()
    noticeVersion = serializers.CharField(allow_blank=True)


class IntakeInput(serializers.Serializer):
    requestId = serializers.UUIDField()
    source = serializers.ChoiceField(choices=list(SOURCE_KIND))
    name = serializers.CharField(max_length=100)
    companyName = serializers.CharField(max_length=140, allow_blank=True, required=False)
    contactEmail = serializers.EmailField(max_length=254)
    consent = serializers.BooleanField()
    noticeVersion = serializers.CharField(max_length=40)
    utm = serializers.DictField(child=serializers.CharField(max_length=180), required=False)

    def validate_utm(self, value):
        if set(value) - set(UTM_KEYS):
            raise serializers.ValidationError("Поддерживаются только стандартные UTM-метки.")
        return value


class IntakeAccepted(serializers.Serializer):
    status = serializers.ChoiceField(choices=["saved"])


class IntakeTooLarge(APIException):
    status_code = 413
    default_code = "intake_too_large"
    default_detail = "Запрос слишком большой."


class BoundedIntakeJSON(JSONParser):
    def parse(self, stream, media_type=None, parser_context=None):
        payload = stream.read(8193)
        if len(payload) > 8192:
            raise IntakeTooLarge()
        return super().parse(BytesIO(payload), media_type=media_type, parser_context=parser_context)


class MarketingPostThrottle(AnonRateThrottle):
    scope = "marketing-intake"

    def get_rate(self):
        return "30/minute"

    def allow_request(self, request, view):
        # A public status GET only reads an environment flag; don't let page views
        # consume the submission budget shared by the upstream Next server.
        return request.method != "POST" or super().allow_request(request, view)


class PublicIntake(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    parser_classes = [BoundedIntakeJSON]
    throttle_classes = [MarketingPostThrottle]

    @extend_schema(responses=IntakeState, tags=["Marketing"])
    def get(self, request):
        version = notice_version()
        return Response({"enabled": bool(version), "noticeVersion": version}, headers={"Cache-Control": "no-store"})

    @extend_schema(request=IntakeInput, responses={202: IntakeAccepted}, tags=["Marketing"])
    def post(self, request):
        version = notice_version()
        if not version:
            return Response({"detail": "Приём запросов пока не включён.", "code": "intake_unavailable"}, status=503)
        s = IntakeInput(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        if not data["consent"] or data["noticeVersion"] != version:
            raise serializers.ValidationError({"consent": "Подтвердите обработку данных по действующему уведомлению."})
        if version.startswith("isolated-synthetic-") and data["contactEmail"].rsplit("@", 1)[-1].casefold() != "example.invalid":
            raise serializers.ValidationError({"contactEmail": "Для вымышленной проверки используйте адрес @example.invalid."})
        source = data["source"]
        # No identifier or contact details leave this anonymous endpoint. A
        # refresh/retry acknowledges the same randomly generated client nonce.
        with transaction.atomic():
            PublicRequest.objects.get_or_create(
                pk=data["requestId"],
                defaults={"kind": SOURCE_KIND[source], "source": source, "name": data["name"],
                          "contact_email": data["contactEmail"], "company_name": data.get("companyName", ""),
                          "utm": data.get("utm", {}), "consent_version": version},
            )
        return Response({"status": "saved"}, status=202, headers={"Cache-Control": "no-store"})


class StaffIntakeRow(serializers.Serializer):
    id = serializers.UUIDField()
    kind = serializers.CharField()
    source = serializers.CharField()
    name = serializers.CharField()
    companyName = serializers.CharField(source="company_name")
    contactEmail = serializers.EmailField(source="contact_email")
    utm = serializers.DictField(child=serializers.CharField())
    createdAt = serializers.DateTimeField(source="created_at")


class LeadCursor(CursorPagination):
    page_size = 40
    ordering = ("-created_at", "-id")


class StaffIntakeList(serializers.Serializer):
    results = StaffIntakeRow(many=True)
    nextCursor = serializers.CharField(allow_null=True)


class StaffIntake(APIView):
    @extend_schema(responses=StaffIntakeList, tags=["Marketing"])
    @transaction.atomic
    def get(self, request):
        actor = require_internal(request, "sales.requests")
        pages = LeadCursor()
        rows = pages.paginate_queryset(PublicRequest.objects.all(), request, view=self)
        next_url = pages.get_next_link()
        # Pass only an opaque pagination token, never a backend URL.
        cursor = parse_qs(urlsplit(next_url).query).get("cursor", [None])[0] if next_url else None
        audit_internal(actor, "marketing.requests.read", target_type="public_requests", target_id="")
        return Response({"results": StaffIntakeRow(rows, many=True).data, "nextCursor": cursor},
                        headers={"Cache-Control": "private, no-store"})
