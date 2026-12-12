"""Stage-5 support: tenant content and an intentionally minimal routing directory."""
from django.conf import settings
from django.db import models

from ..models import TenantModel

CATEGORIES = ("account","moderation","tariff","communications","technical","other")
PRIORITIES = ("low","normal","high","urgent")
STATUSES = ("open","waiting_support","waiting_client","closed")


class SupportIndex(models.Model):
    """Opaque directory only; never stores the subject, files or customer identity."""
    ticket_key = models.UUIDField(primary_key=True)
    company_key = models.UUIDField(db_index=True)
    category = models.CharField(max_length=20)
    priority = models.CharField(max_length=12)
    status = models.CharField(max_length=20)
    has_specialist = models.BooleanField(default=False)
    created_at = models.DateTimeField()
    touched_at = models.DateTimeField(db_index=True)

    class Meta:
        indexes = [models.Index(fields=["status","priority","touched_at"],name="support_routing_list_idx")]


class SupportTicket(TenantModel):
    subject = models.CharField(max_length=160)
    category = models.CharField(max_length=20,choices=[(x,x) for x in CATEGORIES])
    priority = models.CharField(max_length=12,choices=[(x,x) for x in PRIORITIES],default="normal")
    status = models.CharField(max_length=20,choices=[(x,x) for x in STATUSES],default="open")
    requester = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True,related_name="+")
    specialist = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True,related_name="+")
    consent_at = models.DateTimeField()
    consent_version = models.CharField(max_length=32)
    touched_at = models.DateTimeField()
    first_response_at = models.DateTimeField(null=True)
    closed_at = models.DateTimeField(null=True)

    class Meta(TenantModel.Meta):
        indexes = TenantModel.Meta.indexes + [
            models.Index(fields=["company","status","touched_at"],name="support_tenant_list_idx"),
        ]


class SupportReply(TenantModel):
    ticket = models.ForeignKey(SupportTicket,on_delete=models.CASCADE,related_name="replies")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True,related_name="+")
    channel = models.CharField(max_length=16,choices=[("client","client"),("support","support")])
    body = models.TextField(blank=True)
    idempotency_key = models.UUIDField()
    fingerprint = models.CharField(max_length=64)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company","ticket","idempotency_key"],name="support_ticket_reply_key")]


class SupportFile(TenantModel):
    reply = models.ForeignKey(SupportReply,on_delete=models.CASCADE,related_name="files")
    filename = models.CharField(max_length=160)
    media_type = models.CharField(max_length=24)
    size = models.PositiveIntegerField()
    content = models.BinaryField(editable=False)


class SupportHistory(TenantModel):
    ticket = models.ForeignKey(SupportTicket,on_delete=models.CASCADE,related_name="history")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True,related_name="+")
    event = models.CharField(max_length=30)
    previous = models.JSONField(default=dict)
    current = models.JSONField(default=dict)
    actor_kind = models.CharField(max_length=16)
