"""Tenant-owned integration mapping and replay-safe journal; never stores provider tokens."""
from django.db import models
from ..models import TenantModel

class SyncConnection(TenantModel):
    provider = models.CharField(max_length=24)
    target = models.CharField(max_length=160, blank=True)
    status = models.CharField(max_length=26, default="prepared")
    revision = models.PositiveIntegerField(default=1)
    class Meta(TenantModel.Meta):
        constraints=[models.UniqueConstraint(fields=["company","provider"],name="s4_sync_provider_unique")]

class SyncMapping(TenantModel):
    connection=models.ForeignKey(SyncConnection,on_delete=models.CASCADE,related_name="mappings")
    entity=models.CharField(max_length=18)
    local_id=models.UUIDField()
    remote_id=models.CharField(max_length=160)
    fingerprint=models.CharField(max_length=64,blank=True)
    remote_version=models.CharField(max_length=140,blank=True)
    class Meta(TenantModel.Meta):
        constraints=[models.UniqueConstraint(fields=["company","connection","entity","local_id"],name="s4_sync_local_unique"),
            models.UniqueConstraint(fields=["company","connection","remote_id"],name="s4_sync_remote_unique")]

class SyncAttempt(TenantModel):
    connection=models.ForeignKey(SyncConnection,on_delete=models.CASCADE,related_name="attempts")
    mapping=models.ForeignKey(SyncMapping,on_delete=models.SET_NULL,null=True)
    event_id=models.UUIDField()
    fingerprint=models.CharField(max_length=64)
    expected_remote_version=models.CharField(max_length=140,blank=True)
    status=models.CharField(max_length=28)
    reason=models.CharField(max_length=100,blank=True)
    finished_at=models.DateTimeField(null=True)
    class Meta(TenantModel.Meta):
        constraints=[models.UniqueConstraint(fields=["company","connection","event_id"],name="s4_sync_event_unique")]
