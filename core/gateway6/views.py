"""Owner-only HTTP boundary. The synthetic adapter and future server runtime share this contract."""
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from ..auth import BearerAuthentication
from . import gateway
from .catalog import contract as declared_contract


COMPANY = OpenApiParameter("X-Company-ID", str, OpenApiParameter.HEADER, required=True,
                           description="Exact tenant UUID. Owners only, with confirmed recent 2FA.")
MAX_BODY_BYTES = 32768


class GatewayBoundedJSONParser(JSONParser):
    def parse(self, stream, media_type=None, parser_context=None):
        from io import BytesIO
        body = stream.read(MAX_BODY_BYTES + 1)
        if len(body) > MAX_BODY_BYTES:
            gateway.fail(400, "gateway_invalid")
        try:
            return super().parse(BytesIO(body), media_type, parser_context)
        except (ParseError, RecursionError):
            gateway.fail(400, "gateway_invalid")


class GatewayErrorOutput(serializers.Serializer):
    detail = serializers.CharField()
    code = serializers.CharField()


class GatewayStartInput(serializers.Serializer):
    conversationId = serializers.UUIDField(required=False)
    consentId = serializers.UUIDField(required=False)

    def validate(self, attrs):
        if ("conversationId" in attrs) == ("consentId" in attrs):
            raise serializers.ValidationError("Provide exactly one dialogue or prepared grant.")
        return attrs


class GatewayStartOutput(serializers.Serializer):
    sessionId = serializers.UUIDField()
    conversationId = serializers.UUIDField()
    expiresAt = serializers.DateTimeField()
    providerStatus = serializers.ChoiceField(choices=("not_connected",))
    mode = serializers.RegexField(r"^synthetic$")


class GatewayInvokeInput(serializers.Serializer):
    sessionId = serializers.UUIDField()
    operation = serializers.RegexField(gateway.NAME, max_length=45)
    arguments = serializers.DictField()
    idempotencyKey = serializers.RegexField(gateway.KEY, required=False, max_length=96)


class GatewayInvokeOutput(serializers.Serializer):
    sessionId = serializers.UUIDField()
    operation = serializers.CharField()
    result = serializers.DictField()
    replayed = serializers.BooleanField()
    mode = serializers.RegexField(r"^synthetic$")


class GatewayAuditOutput(serializers.Serializer):
    id = serializers.UUIDField()
    operation = serializers.CharField()
    status = serializers.ChoiceField(choices=("succeeded", "replayed", "rejected"))
    code = serializers.CharField(allow_blank=True)
    at = serializers.DateTimeField()
    timelineId = serializers.UUIDField(allow_null=True)


class GatewayStatusEventOutput(serializers.Serializer):
    id = serializers.UUIDField()
    kind = serializers.CharField()
    objectId = serializers.UUIDField()
    conversationId = serializers.UUIDField(allow_null=True)
    correlationId = serializers.UUIDField()
    schemaVersion = serializers.IntegerField(min_value=1)
    occurredAt = serializers.DateTimeField()
    processedAt = serializers.DateTimeField(allow_null=True)
    state = serializers.CharField()
    attempts = serializers.IntegerField(min_value=0)
    code = serializers.CharField(allow_blank=True)


class GatewayStatusOutput(serializers.Serializer):
    providerStatus = serializers.ChoiceField(choices=("not_connected",))
    syntheticEnabled = serializers.BooleanField()
    assistantMode = serializers.CharField(allow_null=True)
    assistantConfigVersion = serializers.CharField(allow_null=True)
    knowledgeVersion = serializers.CharField(allow_null=True)
    history = GatewayAuditOutput(many=True)
    events = GatewayStatusEventOutput(many=True, required=False)


ERRORS = {code: GatewayErrorOutput for code in (400, 401, 403, 404, 409, 429, 503)}
SYNTHETIC_SESSION = "3a673062-0868-42d9-9d7c-03f28501ace6"


class GatewayBaseView(APIView):
    authentication_classes = (BearerAuthentication,)
    permission_classes = (IsAuthenticated,)
    parser_classes = (GatewayBoundedJSONParser,)

    @staticmethod
    def scope(request):
        cid = request.headers.get("X-Company-ID")
        if not cid:
            gateway.fail(400, "gateway_invalid")
        return {"actor": request.user, "company_id": cid, "auth_session_id": request.auth.pk}

    @staticmethod
    def input(request, serializer):
        obj = serializer(data=request.data)
        if not isinstance(request.data, dict) or set(request.data) - set(obj.fields) or not obj.is_valid():
            gateway.fail(400, "gateway_invalid")
        return obj.validated_data

    @staticmethod
    def output(data, serializer):
        return Response(serializer(instance=data).data, headers={"Cache-Control": "private, no-store"})


class GatewayStatusView(GatewayBaseView):
    @extend_schema(operation_id="ai_gateway_status", parameters=[COMPANY], responses={200: GatewayStatusOutput, **ERRORS},
                   description="Private tenant diagnostics and operation metadata. The AI provider is not connected.")
    def get(self, request):
        return self.output(gateway.status(**self.scope(request)), GatewayStatusOutput)


class GatewayStartView(GatewayBaseView):
    @extend_schema(operation_id="ai_gateway_start", parameters=[COMPANY], request=GatewayStartInput,
                   responses={200: GatewayStartOutput, **ERRORS},
                   description="Start or resume the same synthetic dialogue for its owner after the old authentication expires or is revoked.",
                   examples=[OpenApiExample("Existing synthetic dialogue", value={"conversationId": SYNTHETIC_SESSION}, request_only=True),
                             OpenApiExample("Create from a private owner-bound grant", value={"consentId": SYNTHETIC_SESSION}, request_only=True)])
    def post(self, request):
        data = self.input(request, GatewayStartInput)
        return self.output(gateway.start_dialog(conversation_id=data.get("conversationId"), consent_id=data.get("consentId"), **self.scope(request)), GatewayStartOutput)


class GatewayInvokeView(GatewayBaseView):
    @extend_schema(operation_id="ai_gateway_invoke", parameters=[COMPANY], extensions={"x-gateway-contract": declared_contract()}, request=GatewayInvokeInput,
                   responses={200: GatewayInvokeOutput, **ERRORS},
                   description=("Invoke one allowlisted operation with an operation-specific input schema. "
                                "Mutations require an opaque idempotency key; retries recheck live policy."),
                   examples=[
                       OpenApiExample("Read authorized company information", value={"sessionId": SYNTHETIC_SESSION,
                                      "operation": "get_company_info", "arguments": {}}, request_only=True),
                       OpenApiExample("Saved synthetic result", value={"sessionId": SYNTHETIC_SESSION,
                                      "operation": "get_company_info", "result": {"name": "Synthetic Company"},
                                      "replayed": False, "mode": "synthetic"}, response_only=True, status_codes=["200"]),
                       OpenApiExample("Explicit tenant consent required", value={"detail": "Нет действующего согласия для этого тестового диалога.",
                                      "code": "gateway_consent_required"}, response_only=True, status_codes=["403"]),
                   ])
    def post(self, request):
        data = self.input(request, GatewayInvokeInput)
        return self.output(gateway.invoke(session_id=data["sessionId"], operation=data["operation"],
                                          arguments=data["arguments"], idempotency_key=data.get("idempotencyKey"),
                                          **self.scope(request)), GatewayInvokeOutput)
