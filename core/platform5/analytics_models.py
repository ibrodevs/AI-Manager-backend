"""Private, short-lived asynchronous report artifacts, separate from queue history."""
from django.conf import settings
from django.db import models

from core.models import TenantModel


FILE_TYPES = ("csv", "xlsx")
REPORT_STATES = ("queued", "ready", "failed", "expired", "cancelled")
MAX_RESULT = 2 * 1024 * 1024


class AnalyticsReportJob(TenantModel):
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    membership_id = models.UUIDField(editable=False)
    request_tag = models.CharField(max_length=64, editable=False)
    filters = models.JSONField(editable=False)
    timezone = models.CharField(max_length=64, editable=False)
    file_type = models.CharField(max_length=4, editable=False)
    status = models.CharField(max_length=12, default="queued")
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True)
    size = models.PositiveIntegerField(default=0)
    sealed_result = models.BinaryField(null=True, editable=False)

    class Meta(TenantModel.Meta):
        indexes = [
            models.Index(fields=["company", "actor", "created_at"], name="analytics_actor_time"),
            models.Index(fields=["company", "status", "expires_at"], name="analytics_report_expiry"),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(file_type__in=FILE_TYPES, status__in=REPORT_STATES),
                                   name="analytics_valid_report"),
            models.CheckConstraint(condition=(
                models.Q(status="ready", size__range=(1, MAX_RESULT), completed_at__isnull=False,
                         sealed_result__isnull=False) |
                (~models.Q(status="ready") & models.Q(size=0, sealed_result__isnull=True))),
                name="analytics_private_result"),
        ]
