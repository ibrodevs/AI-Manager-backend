"""Voice gateway endpoints (TEL 02, TEL 07–13). Every request is signed by a service key (TEL 10)."""

import json
import logging

from django.http import StreamingHttpResponse
from drf_spectacular.utils import extend_schema
from drf_spectacular.types import OpenApiTypes
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from . import voice_calls, voice_status
from .telephony import apply_event, heartbeat, route_call, run_call_turn, stream_call_turn, verify_service_request


log = logging.getLogger("core.voice_views")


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

    def _signed(self, request):
        """Body of a verified request and the call session token, if any."""
        verify_service_request(request, "POST", request.path, request.body)
        return self._body_dict(request), request.headers.get("X-Call-Session", "")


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


@extend_schema(request=OpenApiTypes.OBJECT, responses={(200, "application/x-ndjson"): OpenApiTypes.STR})
class VoiceCallTurnStreamView(_SignedView):
    """The same turn as JSON lines: `say` pieces that may be spoken at once, then `final` or `error`."""

    def post(self, request, call_id):
        data, token = self._signed(request)
        response = StreamingHttpResponse(self._lines(call_id, token, data), content_type="application/x-ndjson")
        response["Cache-Control"] = "no-store"
        response["X-Accel-Buffering"] = "no"  # a proxy must not hold the first sentence back
        return response

    @staticmethod
    def _lines(call_id, token, data):
        def line(value):
            return json.dumps(value, ensure_ascii=False, default=str) + "\n"

        turn, spoken = stream_call_turn(call_id, token, data), []
        try:
            while True:
                try:
                    piece = next(turn)
                except StopIteration as done:
                    reply, said = done.value, " ".join(spoken)
                    text = reply["text"]
                    rest = text[len(said):].strip() if text.startswith(said) else text
                    yield line({"type": "final", "reply": reply, "remainder": rest})
                    return
                spoken.append(piece)
                yield line({"type": "say", "text": piece})
        except APIException as exc:
            detail = exc.detail if isinstance(exc.detail, dict) else {"detail": str(exc.detail)}
            yield line({"type": "error", "status": exc.status_code, "body": detail})
        except Exception:
            log.exception("voice turn stream failed")
            yield line({"type": "error", "status": 500, "body": {"detail": "Внутренняя ошибка.", "reason": "internal"}})
        finally:
            turn.close()


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
class VoiceCallActionView(_SignedView):
    """Small requests of a live call: heartbeat, reports, fallback, speech-to-speech functions."""

    ACTIONS = {
        "heartbeat": lambda call_id, token, data: heartbeat(call_id, token),
        "report": voice_calls.record_report,
        "fallback": voice_calls.fallback,
        "context": lambda call_id, token, data: voice_calls.realtime_context(call_id, token),
        "tools": voice_calls.realtime_tool,
    }
    action = None

    def post(self, request, call_id):
        data, token = self._signed(request)
        return Response(self.ACTIONS[self.action](call_id, token, data))


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
class VoiceRecordingStartView(_SignedView):
    """Registers the audio of a call and returns a short upload link."""

    def post(self, request):
        return Response(voice_calls.start_recording(self._signed(request)[0]))


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
class VoiceRecordingCompleteView(_SignedView):
    """Confirms an upload after Django has read the object itself."""

    def post(self, request):
        return Response(voice_calls.finish_recording(self._signed(request)[0]))


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
class VoiceStatusView(_SignedView):
    """Self-report of a voice worker: which external services answer right now."""

    def post(self, request):
        return Response(voice_status.save_report(self._signed(request)[0]))
