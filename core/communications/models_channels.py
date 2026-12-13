"""Official provider bindings. Secrets are encrypted and never API-serialized."""
from django.db import models
from django.db.models import Q
from ..models import TenantModel


class ChannelBinding(TenantModel):
    provider = models.CharField(max_length=20)
    account_id = models.CharField(max_length=80)
    credentials = models.BinaryField(default=bytes, editable=False)
    status = models.CharField(max_length=24, default="awaiting_webhook")
    challenge_at = models.DateTimeField(null=True)
    inbound_at = models.DateTimeField(null=True)
    disconnected_at = models.DateTimeField(null=True)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["company","provider"], condition=Q(disconnected_at__isnull=True),name="comm_one_active_provider"),
        ]


class ChannelReceipt(TenantModel):
    binding = models.ForeignKey(ChannelBinding,on_delete=models.CASCADE)
    provider_ref = models.CharField(max_length=160)
    peer = models.CharField(max_length=100,blank=True)
    status = models.CharField(max_length=16)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["binding","provider_ref","status"],name="comm_channel_receipt"),
        ]
