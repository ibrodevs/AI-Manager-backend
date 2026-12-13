from django.conf import settings
from django.db import models
from .models import TenantModel


class KnowledgeEntry(TenantModel):
    kind = models.CharField(max_length=24)
    title = models.CharField(max_length=160)
    category = models.CharField(max_length=80, blank=True)
    tags = models.JSONField(default=list)
    body = models.TextField(blank=True)
    assistant_allowed = models.BooleanField(default=False)
    status = models.CharField(max_length=16, default="ready")
    source_name = models.CharField(max_length=160, blank=True)
    source_kind = models.CharField(max_length=12, blank=True)
    # Sealed staging only; never part of the editable or published contract.
    pending_file = models.BinaryField(null=True, editable=False)
    pending_until = models.DateTimeField(null=True, editable=False)
    updated_at = models.DateTimeField(auto_now=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)

    class Meta(TenantModel.Meta):
        indexes = [*TenantModel.Meta.indexes, models.Index(fields=["company", "kind", "archived_at"])]


IMPORT_STATES = ("queued", "ready", "failed", "expired", "cancelled")


class ServiceImportJob(TenantModel):
    """Only the private pending buffer has a copy of the original CSV."""
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    membership_id = models.UUIDField(editable=False)
    version = models.CharField(max_length=16, editable=False)
    request_tag = models.CharField(max_length=64, editable=False)
    currency = models.CharField(max_length=3, editable=False)
    row_count = models.PositiveSmallIntegerField(editable=False)
    status = models.CharField(max_length=12, default="queued")
    error_code = models.CharField(max_length=24, blank=True)
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True)
    pending_file = models.BinaryField(null=True, editable=False)

    class Meta(TenantModel.Meta):
        indexes = [
            models.Index(fields=["company", "actor", "created_at"], name="service_import_actor_time"),
            models.Index(fields=["company", "status", "expires_at"], name="service_import_expiry"),
        ]
        constraints = [
            models.CheckConstraint(condition=models.Q(status__in=IMPORT_STATES, row_count__range=(1, 300)),
                                   name="service_import_valid"),
            models.CheckConstraint(condition=(
                models.Q(status="queued", pending_file__isnull=False, completed_at__isnull=True) |
                (~models.Q(status="queued") & models.Q(pending_file__isnull=True, completed_at__isnull=False))),
                name="service_import_temporary"),
        ]
