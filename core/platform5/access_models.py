"""Minimal append-only metadata for actions in the internal control plane."""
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
