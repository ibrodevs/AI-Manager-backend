"""Voice gateway endpoints (TEL 02, TEL 07–13). Every request is signed by a service key (TEL 10)."""

from drf_spectacular.utils import extend_schema
from drf_spectacular.types import OpenApiTypes
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from .telephony import apply_event, route_call, run_call_turn, verify_service_request


class _SignedView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]
    # Gateway traffic comes from one address and is authorised by its signature, which is checked first.
    # IP-based anonymous throttling would otherwise refuse legitimate calls.
    throttle_classes = []

    def _body_dict(self, request):
        data = request.data
        if not isinstance(data, dict):
            raise ValidationError("Ожидается JSON-объект.")
        return data


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
class VoiceRouteView(_SignedView):
    """Routes an inbound call by dialed number and trunk; applies admission and line limits."""

    def post(self, request):
        raw = request.body
        verify_service_request(request, "POST", request.path, raw)
        return Response(route_call(self._body_dict(request)))


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
class VoiceCallTurnView(_SignedView):
    """One caller utterance. The same orchestrator and server functions as the cabinet chat."""

    def post(self, request, call_id):
        raw = request.body
        verify_service_request(request, "POST", request.path, raw)
        token = request.headers.get("X-Call-Session", "")
        return Response(run_call_turn(call_id, token, self._body_dict(request)))


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
class VoiceEventView(_SignedView):
    """Signed lifecycle events (schemaVersion 2). Stored before acknowledgement (TEL 12)."""

    def post(self, request):
        raw = request.body
        verify_service_request(request, "POST", request.path, raw)
        return Response(apply_event(self._body_dict(request), raw))


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
class VoiceTransferResultView(_SignedView):
    """Gateway reports how a staff leg ended. Bound to the call's session token (TEL 10)."""

    def post(self, request, call_id):
        from .telephony import authorize_session, record_transfer_result
        from django.db import transaction
        from .middleware import set_tenant

        raw = request.body
        verify_service_request(request, "POST", request.path, raw)
        token = request.headers.get("X-Call-Session", "")
        data = self._body_dict(request)
        call = authorize_session(call_id, token)
        with transaction.atomic():
            set_tenant(call.company_id)
            from . import models as m
            locked = m.Call.objects.select_for_update().get(pk=call.pk)
            result = record_transfer_result(
                locked, str(data.get("transferId", "")), str(data.get("result", "")), data.get("waitMs", 0)
            )
        return Response(result)


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
class VoiceReconcileView(_SignedView):
    """Open calls of one trunk, for the gateway to compare with its media service after a restart (TEL 20)."""

    def post(self, request):
        from .telephony import reconcile_open_calls

        raw = request.body
        verify_service_request(request, "POST", request.path, raw)
        return Response({"calls": reconcile_open_calls(self._body_dict(request).get("trunkId"))})
