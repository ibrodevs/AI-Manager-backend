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
    updated_at = models.DateTimeField(auto_now=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)

    class Meta(TenantModel.Meta):
        indexes = [*TenantModel.Meta.indexes, models.Index(fields=["company", "kind", "archived_at"])]
