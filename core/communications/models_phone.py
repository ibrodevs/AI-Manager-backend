from django.conf import settings
from django.db import models

from core.models import TenantModel


class PhonePolicy(TenantModel):
    number = models.OneToOneField("core.PhoneNumber", on_delete=models.CASCADE)
    pool = models.CharField(max_length=8, default="work")
    mode = models.CharField(max_length=12, default="callback")
    max_queue = models.PositiveSmallIntegerField(default=8)
    operator = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    asset_ref = models.CharField(max_length=80, blank=True)


class PhoneLeg(TenantModel):
    call = models.OneToOneField("core.Call", on_delete=models.CASCADE)
    direction = models.CharField(max_length=8, default="inbound")
    source = models.CharField(max_length=12, default="synthetic")
    pool = models.CharField(max_length=8, default="work")
    route = models.CharField(max_length=12, default="callback")
    route_state = models.CharField(max_length=12, default="assigned")

    class Meta(TenantModel.Meta):
        indexes = TenantModel.Meta.indexes + [models.Index(fields=["company", "route_state", "created_at"])]


class PhoneNote(TenantModel):
    call = models.ForeignKey("core.Call", on_delete=models.CASCADE)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    text = models.CharField(max_length=1000)


class PhoneCallback(TenantModel):
    call = models.OneToOneField("core.Call", on_delete=models.CASCADE)
    lead = models.OneToOneField("core.Lead", null=True, on_delete=models.SET_NULL)
    state = models.CharField(max_length=20, default="open")


class PhoneMedia(TenantModel):
    recording = models.OneToOneField("core.CallRecording", on_delete=models.CASCADE)
    data = models.BinaryField(editable=False)
    source = models.CharField(max_length=12, default="synthetic")
