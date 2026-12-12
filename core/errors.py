"""API error envelope; keep the legacy detail string for existing clients."""
from http import HTTPStatus

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_exception_handler, set_rollback


def error_body(detail, code, fields=None):
    data = {"detail": str(detail), "code": code}
    if fields:
        data["fields"] = fields
    return data


def exception_handler(exc, context):
    if isinstance(exc, DjangoValidationError):
        fields = getattr(exc, "message_dict", None)
        return Response(error_body("Проверьте формат полей.", "invalid", fields), status=400)
    if isinstance(exc, IntegrityError):
        set_rollback()
        return Response(
            error_body("Конфликт данных. Обновите страницу и повторите.", "conflict"),
            status=409,
        )
    # The stage-1 generic command API still translates these input failures.
    # Do not turn unexpected internal programming errors elsewhere into 400s.
    if isinstance(exc, (IndexError, KeyError, TypeError, ValueError)):
        view = context.get("view")
        if view and type(view).__name__ in {"ReadView", "CommandView", "ProviderEventView"}:
            return Response(error_body("Некорректные параметры запроса.", "invalid"), status=400)

    response = drf_exception_handler(exc, context)
    if response is None:
        return None

    original = response.data
    if isinstance(original, dict) and isinstance(original.get("detail"), str):
        detail = original["detail"]
        fields = {key: val for key, val in original.items() if key not in {"detail", "reason", "reasons"}}
    elif isinstance(exc, ValidationError):
        if isinstance(original, (list, tuple)) and original:
            detail, fields = original[0], None
        else:
            detail, fields = "Проверьте формат полей.", original
    else:
        detail, fields = HTTPStatus(response.status_code).phrase, None
    code = exc.get_codes() if isinstance(exc, APIException) else None
    if not isinstance(code, str):
        code = getattr(detail, "code", getattr(exc, "default_code", None))
    if not isinstance(code, str):
        code = {403: "permission_denied", 404: "not_found"}.get(response.status_code, "request_error")
    response.data = error_body(detail, code, fields)
    if isinstance(original, dict):
        # Preserve established contract fields from voice/AI legacy API.
        for name in ("reason", "reasons"):
            if name in original:
                response.data[name] = original[name]
    return response


class VersionedApiErrorMiddleware:
    """Normalise manually returned DRF errors before rendering, not in logs."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_template_response(self, request, response):
        if not request.path.startswith("/api/v1/") or not 400 <= response.status_code < 500:
            return response
        if not isinstance(response, Response) or not isinstance(response.data, dict):
            return response
        current = response.data
        if isinstance(current.get("detail"), str):
            code = {
                400: "invalid", 401: "not_authenticated", 403: "permission_denied",
                404: "not_found", 405: "method_not_allowed", 409: "conflict",
                429: "throttled",
            }.get(response.status_code, "request_error")
            response.data = {**current, "code": current.get("code", code)}
        return response
