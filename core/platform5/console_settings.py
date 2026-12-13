"""Only typed, reversible controls for the existing internal incident surfaces."""
from django.db import IntegrityError, transaction
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.parsers import JSONParser
from rest_framework.views import APIView

from core.identity import require_recent_mfa
from core.organization import StrictSerializer
from .access import CAPABILITIES, audit_internal, require_internal
from .access_models import PlatformConsoleRevision
from .access_views import output, parsed, result_schema


class ConsoleConflict(APIException):
    status_code = 409
    default_code = "settings_conflict"
    default_detail = "Настройки уже изменились. Обновите страницу и проверьте текущую версию."


class PresentationValues(StrictSerializer):
    incidentPreviewEnabled = serializers.BooleanField(source="incident_preview_enabled")
    incidentPreviewAudience = serializers.ChoiceField(source="incident_preview_audience",
                                                     choices=PlatformConsoleRevision.AUDIENCES)
    incidentPreviewLimit = serializers.IntegerField(source="incident_preview_limit", min_value=1, max_value=5)
    incidentOrder = serializers.ChoiceField(source="incident_order", choices=PlatformConsoleRevision.ORDERS)


class ChangeConsoleSettings(PresentationValues):
    version = serializers.IntegerField(min_value=0, max_value=2_147_483_646)
    reason = serializers.CharField(min_length=8, max_length=150)

    def to_internal_value(self, data):
        # No coercion of JSON strings, numeric flags or true/false as integers.
        if isinstance(data, dict):
            if set(data) - set(self.fields):
                raise ValidationError({"non_field_errors": ["Разрешены только настройки отображения журнала."]})
            for key, expected in (("incidentPreviewEnabled", bool), ("incidentPreviewLimit", int), ("version", int)):
                if key in data and type(data[key]) is not expected:
                    raise ValidationError({key: "Некорректный тип значения."})
        return super().to_internal_value(data)


class ConsoleSettingsResult(PresentationValues):
    version = serializers.IntegerField()
    updatedAt = serializers.DateTimeField(source="updated_at", allow_null=True)
    canManage = serializers.SerializerMethodField()

    def get_canManage(self, row) -> bool:
        return bool(CAPABILITIES["settings.manage"].intersection(self.context["actor"].platform_operation_roles))


RESULT = result_schema("Settings", ConsoleSettingsResult())
ERROR = {"$ref": "#/components/schemas/CoreApiError"}


def response_for(row, actor):
    return output(ConsoleSettingsResult(row, context={"actor": actor}).data)


class ConsoleSettings(APIView):
    parser_classes = (JSONParser,)

    @extend_schema(operation_id="platform_console_settings", responses={200: RESULT, 401: ERROR, 403: ERROR},
                   tags=["Internal control"])
    def get(self, request):
        actor = require_internal(request, "settings.inspect")
        return response_for(PlatformConsoleRevision.current(), actor)

    # PATCH is a complete, versioned command rather than a partial model edit.
    @extend_schema(operation_id="platform_console_settings_change", request=ChangeConsoleSettings(read_only=True),
                   responses={200: RESULT, 400: ERROR, 401: ERROR, 403: ERROR, 409: ERROR, 415: ERROR},
                   description="Requires all four presentation values, current version, reason and recent owner MFA.",
                   tags=["Internal control"])
    @transaction.atomic
    def patch(self, request):
        reason = request.data.get("reason") if isinstance(request.data, dict) else None
        actor = require_internal(request, "settings.manage", reason=reason)
        require_recent_mfa(request)
        values = parsed(ChangeConsoleSettings, request.data)
        values.pop("reason")
        current = PlatformConsoleRevision.current()
        if values.pop("version") != current.version:
            raise ConsoleConflict()
        if all(getattr(current, key) == value for key, value in values.items()):
            return response_for(current, actor)

        # Append-only CAS: even two distinct owners starting at version zero
        # compete for the same primary key. A stale writer cannot overwrite it.
        version = current.version + 1
        try:
            with transaction.atomic():
                revised = PlatformConsoleRevision.objects.create(version=version, **values)
        except IntegrityError:
            if PlatformConsoleRevision.objects.filter(version=version).exists():
                raise ConsoleConflict() from None
            raise
        audit_internal(actor, "settings.change", target_type="platform_console", target_id="incident_display",
                       metadata={"previousVersion": current.version, "version": version,
                                 "before": PresentationValues(current).data, "after": PresentationValues(revised).data})
        return response_for(revised, actor)
