"""Versioned provider-free REST API; every response is deliberately non-cacheable."""
from io import BytesIO

from django.conf import settings
from django.db import transaction
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.auth import BearerAuthentication
from core.platform5.access import audit_internal, require_internal
from . import serializers as ins, services as demo
from .models import DemoTemplate

ERR = {code: ins.DemoError for code in (400, 401, 403, 404, 409, 429, 503)}
SESSION = OpenApiParameter("X-Demo-Token", str, OpenApiParameter.HEADER, required=True,
                           description="Private server-to-server demo session token. Not a URL parameter.")
PREVIOUS = OpenApiParameter("X-Demo-Token", str, OpenApiParameter.HEADER, required=False,
                            description="BFF passes this browser's existing demo cookie, if any.")
RESULT = OpenApiParameter("X-Demo-Result-Token", str, OpenApiParameter.HEADER, required=True,
                          description="Separate short-lived read-only result credential. Never a URL query.")
COMPANY = OpenApiParameter("X-Company-ID", str, OpenApiParameter.HEADER, required=True,
                           description="Exact selected company, active owner membership and recent MFA required.")


class SmallJSON(JSONParser):
    max_bytes = 12_288

    def parse(self, stream, media_type=None, parser_context=None):
        data = stream.read(self.max_bytes + 1)
        if len(data) > self.max_bytes:
            demo.fail(400, "demo_body_too_large", "Слишком большой запрос.")
        try:
            return super().parse(BytesIO(data), media_type, parser_context)
        except (ParseError, RecursionError):
            demo.fail(400, "demo_invalid_json", "Некорректный JSON.")


class AdminTemplateJSON(SmallJSON):
    # Authorized full role edits include up to twelve bounded rich FAQ entries.
    max_bytes = 98_304


class PrivateResponse(APIView):
    parser_classes = (SmallJSON,)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "private, no-store"
        response["Referrer-Policy"] = "no-referrer"
        response["X-Robots-Tag"] = "noindex, nofollow"
        return response

    def handle_exception(self, exc):
        response = super().handle_exception(exc)
        if getattr(exc, "demo_code", None) and isinstance(response.data, dict):
            response.data["code"] = exc.demo_code
        return response


class Anonymous(PrivateResponse):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    # Application limit is atomically enforced in PostgreSQL, not process-memory DRF scope.
    throttle_classes = ()


class Authenticated(PrivateResponse):
    authentication_classes = (BearerAuthentication,)
    permission_classes = (IsAuthenticated,)


def read_serializer(cls, request, **options):
    ser = cls(data=request.data, **options)
    ser.is_valid(raise_exception=True)
    return ser.validated_data


def templates():
    return {"enabled": settings.DEMONSTRATION_ENABLED,
            "templates": ([demo.template_dict(x) for x in DemoTemplate.objects.order_by("slug")]
                          if settings.DEMONSTRATION_ENABLED else [])}


class Templates(Anonymous):
    @extend_schema(responses={200: ins.DemoTemplateIndexOutput})
    def get(self, request):
        return Response(templates())


class Start(Anonymous):
    @extend_schema(parameters=[PREVIOUS], request=ins.DemoStartInput, responses={201: ins.DemoStarted, **ERR})
    def post(self, request):
        data = read_serializer(ins.DemoStartInput, request)
        return Response(demo.start(data, prior_token=request.headers.get("X-Demo-Token")), status=201)


class Session(Anonymous):
    @extend_schema(parameters=[SESSION], responses={200: ins.DemoSessionEnvelope, **ERR})
    def get(self, request):
        demo.enabled()
        with demo.scoped_session(request.headers.get("X-Demo-Token")) as (row, _):
            return Response({"session": demo.public_view(row)})


class Action(Anonymous):
    @extend_schema(parameters=[SESSION], request=ins.DemoActionInput, responses={200: ins.DemoChanged, **ERR})
    def post(self, request):
        data = read_serializer(ins.DemoActionInput, request)
        return Response(demo.action(request.headers.get("X-Demo-Token"), data))


class Result(Anonymous):
    @extend_schema(parameters=[SESSION], responses={200: ins.DemoSessionEnvelope, **ERR})
    def get(self, request):
        return Response(demo.read_result(request.headers.get("X-Demo-Token")))


class Shared(Anonymous):
    @extend_schema(parameters=[RESULT], responses={200: ins.DemoSessionEnvelope, **ERR})
    def get(self, request):
        return Response(demo.read_result(request.headers.get("X-Demo-Result-Token"), shared=True))


class AdminTemplates(Authenticated):
    @extend_schema(operation_id="demo_admin_template_list", responses={200: ins.DemoTemplateIndexOutput, **ERR})
    def get(self, request):
        demo.enabled()
        require_internal(request, "demonstration.manage")
        return Response(templates())


class AdminTemplate(Authenticated):
    parser_classes = (AdminTemplateJSON,)

    @extend_schema(operation_id="demo_admin_template_get", responses={200: ins.DemoTemplateSingleOutput, **ERR})
    def get(self, request, slug: str):
        demo.enabled()
        require_internal(request, "demonstration.manage")
        return Response({"template": demo.template_dict(demo.template_for(slug))})

    @extend_schema(request=ins.DemoTemplatePatchInput, responses={200: ins.DemoTemplateSingleOutput, **ERR})
    @transaction.atomic
    def patch(self, request, slug: str):
        demo.enabled()
        actor = require_internal(request, "demonstration.manage")
        fields = read_serializer(ins.DemoTemplatePatchInput, request, partial=True)
        row = demo.template_for(slug, lock=True)
        if fields["expectedVersion"] != row.version:
            demo.fail(409, "demo_template_changed", "Шаблон изменён. Откройте его заново.")
        update = {k: v for k, v in fields.items() if k != "expectedVersion"}
        merged = ins.DemoTemplateConfig(data={**row.content, **update})
        merged.is_valid(raise_exception=True)
        row.content = dict(merged.validated_data)
        row.version += 1
        row.save(update_fields=["content", "version"])
        audit_internal(actor, "demo.template.updated", target_type="demo_template", target_id=slug,
                       metadata={"version": row.version})
        return Response({"template": demo.template_dict(row)})


class ReviewLookup(Authenticated):
    @extend_schema(request=ins.DemoReviewLookup, responses={200: ins.DemoReviewOutput, **ERR})
    @transaction.atomic
    def post(self, request):
        demo.enabled()
        data = read_serializer(ins.DemoReviewLookup, request)
        actor = require_internal(request, "demonstration.review", reason=data["reason"], sensitive=True)
        with demo.scoped_session(data["code"], field="code_digest") as (row, _):
            if row.mode != "your_business" or not row.source_authorized_at:
                demo.unavailable()
            audit_internal(actor, "demo.review.inspected", target_type="demo_session", target_id=row.pk)
            return Response(demo.review_view(row))


class Review(Authenticated):
    @extend_schema(request=ins.DemoReviewInput, responses={200: ins.DemoReviewOutput, **ERR})
    @transaction.atomic
    def post(self, request):
        demo.enabled()
        data = read_serializer(ins.DemoReviewInput, request)
        actor = require_internal(request, "demonstration.review", reason=data["reason"], sensitive=True)
        with demo.scoped_session(data["code"], field="code_digest", mutate=True) as (row, now):
            if row.mode != "your_business" or not row.source_authorized_at:
                demo.unavailable()
            if row.transferred_at or data["expectedVersion"] != row.review_version:
                demo.fail(409, "demo_review_changed", "Данные уже перенесены или проверка изменилась.")
            row.review_status = data["decision"]
            row.review_version += 1
            row.reviewed_at = now
            row.review_fields = dict(data.get("fields", {}))
            row.save(update_fields=["review_status", "review_version", "review_fields", "reviewed_at"])
            audit_internal(actor, "demo.review.decided", target_type="demo_session", target_id=row.pk,
                           metadata={"version": row.review_version, "decision": row.review_status})
            return Response(demo.review_view(row))


class TransferPreview(Authenticated):
    @extend_schema(parameters=[COMPANY], request=ins.DemoCodeInput, responses={200: ins.DemoTransferOutput, **ERR})
    def post(self, request):
        return Response(demo.transfer(request, read_serializer(ins.DemoCodeInput, request), preview=True))


class Transfer(Authenticated):
    @extend_schema(parameters=[COMPANY], request=ins.DemoTransferInput, responses={200: ins.DemoTransferOutput, **ERR})
    def post(self, request):
        return Response(demo.transfer(request, read_serializer(ins.DemoTransferInput, request)))
