"""Internal platform records, without tenant payloads or customer identifiers."""
from uuid import uuid4

from django.conf import settings
from django.db import models


class PlatformOperationAudit(models.Model):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    action = models.CharField(max_length=72, db_index=True)
    role_snapshot = models.JSONField(default=list)
    target_type = models.CharField(max_length=40)
    target_id = models.CharField(max_length=72)
    reason = models.CharField(max_length=254, blank=True)
    outcome = models.CharField(max_length=24, default="success")
    metadata = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [models.Index(fields=["target_type", "target_id", "-created_at"])]


class PlatformIncident(models.Model):
    """One internal signal, not a copy of any customer or provider record."""

    COMPONENTS = ("web", "api", "database", "worker", "integrations")
    SEVERITIES = ("low", "medium", "high", "critical")
    STATUSES = ("open", "in_progress", "resolved")

    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    signal_key = models.CharField(max_length=16, unique=True)
    component = models.CharField(max_length=16, choices=[(value, value) for value in COMPONENTS])
    severity = models.CharField(max_length=10, choices=[(value, value) for value in SEVERITIES])
    status = models.CharField(max_length=12, choices=[(value, value) for value in STATUSES], default="open")
    version = models.PositiveIntegerField(default=1)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    resolved_at = models.DateTimeField(null=True)

    @classmethod
    def counters(cls, filters=None):
        # Both surfaces use the same unfiltered totals. For a list, count
        # rows matching the filters in that same database snapshot.
        extra = {"matched": models.Count("pk", filter=models.Q(**filters))} if filters is not None else {}
        return cls.objects.aggregate(
            open=models.Count("pk", filter=models.Q(status="open")),
            inProgress=models.Count("pk", filter=models.Q(status="in_progress")),
            resolved=models.Count("pk", filter=models.Q(status="resolved")),
            total=models.Count("pk"),
            **extra,
        )

    class Meta:
        indexes = [
            models.Index(fields=["-created_at", "-id"], name="platform_incident_page"),
            models.Index(fields=["status", "-created_at"], name="platform_incident_status"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(status="open", version=1, resolved_at__isnull=True)
                    | models.Q(status="in_progress", version=2, resolved_at__isnull=True)
                    | models.Q(status="resolved", version=3, resolved_at__isnull=False)
                ),
                name="platform_incident_lifecycle",
            ),
        ]


class PlatformConsoleRevision(models.Model):
    """History of a closed set of presentation controls, never arbitrary settings."""

    AUDIENCES = ("owners", "operators")
    ORDERS = ("newest", "active_first")

    version = models.PositiveIntegerField(primary_key=True)
    incident_preview_enabled = models.BooleanField(default=False)
    incident_preview_audience = models.CharField(max_length=12, default="owners")
    incident_preview_limit = models.PositiveSmallIntegerField(default=3)
    incident_order = models.CharField(max_length=16, default="newest")
    updated_at = models.DateTimeField(auto_now_add=True)

    @classmethod
    def current(cls):
        # Version zero is a read-only baseline, not a write performed by GET.
        return cls.objects.order_by("-version").first() or cls(version=0)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=(
                    models.Q(version__gte=1, incident_preview_limit__range=(1, 5))
                    & models.Q(incident_preview_audience__in=("owners", "operators"))
                    & models.Q(incident_order__in=("newest", "active_first"))
                ),
                name="console_revision_allowed",
            ),
        ]
