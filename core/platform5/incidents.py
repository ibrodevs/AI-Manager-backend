"""Manual platform incidents. No tenant scope, external publisher, or outbound alerts."""
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.views import APIView

from core.organization import StrictSerializer
from .access import CAPABILITIES, audit_internal, require_internal
from .access_models import PlatformIncident, PlatformOperationAudit
from .access_views import ControlIncidentCounters, nested_schema, output, parsed, result_schema


class IncidentConflict(APIException):
    status_code = 409
    default_code = "incident_conflict"
    default_detail = "Состояние инцидента изменилось или переход недоступен. Обновите список."


class IncidentListing(StrictSerializer):
    status = serializers.ChoiceField(choices=PlatformIncident.STATUSES, required=False)
    component = serializers.ChoiceField(choices=PlatformIncident.COMPONENTS, required=False)
    severity = serializers.ChoiceField(choices=PlatformIncident.SEVERITIES, required=False)
    limit = serializers.IntegerField(min_value=1, max_value=50, default=25)
    offset = serializers.IntegerField(min_value=0, max_value=2_147_483_647, default=0)


class RegisterIncident(StrictSerializer):
    signalKey = serializers.RegexField(r"^(INC|OPS)-[0-9]{4,12}$", max_length=16)
    component = serializers.ChoiceField(choices=PlatformIncident.COMPONENTS)
    severity = serializers.ChoiceField(choices=PlatformIncident.SEVERITIES)
    reason = serializers.CharField(min_length=8, max_length=150)


class ChangeIncident(StrictSerializer):
    status = serializers.ChoiceField(choices=("in_progress", "resolved"))
    version = serializers.IntegerField(min_value=1, max_value=3)
    reason = serializers.CharField(min_length=8, max_length=150)


class IncidentResult(serializers.Serializer):
    id = serializers.UUIDField()
    signalKey = serializers.CharField(source="signal_key")
    component = serializers.ChoiceField(choices=PlatformIncident.COMPONENTS)
    severity = serializers.ChoiceField(choices=PlatformIncident.SEVERITIES)
    status = serializers.ChoiceField(choices=PlatformIncident.STATUSES)
    version = serializers.IntegerField()
    createdAt = serializers.DateTimeField(source="created_at")
    updatedAt = serializers.DateTimeField(source="updated_at")
    resolvedAt = serializers.DateTimeField(source="resolved_at", allow_null=True)


PAGE = result_schema("Incidents", nested_schema(
    "IncidentPage", items=IncidentResult(many=True), total=serializers.IntegerField(),
    nextOffset=serializers.IntegerField(allow_null=True), canManage=serializers.BooleanField(),
    counters=ControlIncidentCounters(),
))
REGISTRATION = result_schema("IncidentRegistration", nested_schema(
    "IncidentRegistration", incident=IncidentResult(), replayed=serializers.BooleanField(),
))
ERROR = {"$ref": "#/components/schemas/CoreApiError"}
ERRORS = {400: ERROR, 401: ERROR, 403: ERROR, 429: ERROR}


def manager(request):
    reason = request.data.get("reason") if isinstance(request.data, dict) else None
    return require_internal(request, "incidents.manage", reason=reason)


def record(actor, row, action):
    # The procedure reason goes exclusively to the existing append-only audit.
    audit_internal(actor, action, target_type="platform_incident", target_id=row.pk,
                   metadata={"component": row.component, "severity": row.severity,
                             "status": row.status, "version": row.version})


class IncidentCollection(APIView):
    @extend_schema(operation_id="platform_incidents_list", parameters=[IncidentListing],
                   responses={200: PAGE, **ERRORS}, tags=["Internal control"],
                   description="Counters cover the full registry; total and pagination refer to the filtered list.")
    def get(self, request):
        actor = require_internal(request, "incidents.inspect")
        values = parsed(IncidentListing, request.query_params)
        offset, limit = values.pop("offset"), values.pop("limit")
        stats = PlatformIncident.counters(filters=values)
        total = stats.pop("matched")
        items = PlatformIncident.objects.filter(**values).order_by("-created_at", "-id")[offset:offset + limit]
        return output({
            "items": IncidentResult(items, many=True).data, "total": total, "counters": stats,
            "nextOffset": offset + limit if offset + limit < total else None,
            "canManage": bool(CAPABILITIES["incidents.manage"].intersection(actor.platform_operation_roles)),
        })

    @extend_schema(operation_id="platform_incidents_register", request=RegisterIncident,
                   responses={201: REGISTRATION, 200: REGISTRATION, 409: ERROR, **ERRORS}, tags=["Internal control"],
                   description="An identical signal returns its current state. Changed registration data conflicts.")
    @transaction.atomic
    def post(self, request):
        actor = manager(request)
        data = parsed(RegisterIncident, request.data)
        # A unique key serializes simultaneous registrations even by separate owners.
        row, created = PlatformIncident.objects.select_for_update().get_or_create(
            signal_key=data["signalKey"], defaults={"component": data["component"], "severity": data["severity"]},
        )
        if created:
            record(actor, row, "incident.register")
        else:
            matches = (row.component == data["component"] and row.severity == data["severity"]
                       and PlatformOperationAudit.objects.filter(
                           target_type="platform_incident", target_id=str(row.pk), action="incident.register",
                           reason=actor.platform_operation_reason,
                       ).exists())
            if not matches:
                raise IncidentConflict("Номер уже занят другим сигналом. Проверьте исходные данные.")
        return output({"incident": IncidentResult(row).data, "replayed": not created}, status=201 if created else 200)


class IncidentTransition(APIView):
    # This is a complete transition command, not a partial model update.
    # Keep all three child fields required in the generated PATCH schema.
    @extend_schema(operation_id="platform_incidents_transition", request=ChangeIncident(read_only=True),
                   responses={200: result_schema("Incident", IncidentResult()), 404: ERROR, 409: ERROR, **ERRORS},
                   tags=["Internal control"], description="Requires status, current version and reason. open → in_progress → resolved.")
    @transaction.atomic
    def patch(self, request, incident_id):
        actor = manager(request)
        data = parsed(ChangeIncident, request.data)
        row = get_object_or_404(PlatformIncident.objects.select_for_update(), pk=incident_id)
        next_status = {"open": "in_progress", "in_progress": "resolved"}.get(row.status)
        if data["version"] != row.version or data["status"] != next_status:
            raise IncidentConflict()
        row.status = next_status
        row.version += 1
        if next_status == "resolved":
            row.resolved_at = timezone.now()
        row.save(update_fields=["status", "version", "resolved_at", "updated_at"])
        record(actor, row, "incident." + next_status)
        return output(IncidentResult(row).data)
