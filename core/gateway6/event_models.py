from django.db import models

from core.models import TenantModel


class GatewayEvent(TenantModel):
    kind = models.CharField(max_length=40)
    source_key = models.CharField(max_length=64)
    object_id = models.UUIDField()
    correlation_id = models.UUIDField(db_index=True)
    conversation_id = models.UUIDField(null=True, blank=True)
    schema_version = models.PositiveSmallIntegerField(default=1)
    occurred_at = models.DateTimeField()
    processed_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company", "kind", "source_key"], name="gateway6_event_source_unique")]
