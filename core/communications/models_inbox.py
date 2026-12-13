"""Tenant-scoped Inbox persistence on the existing conversation/message stream."""
from django.conf import settings
from django.db import models
from django.utils import timezone

from ..models import Conversation, Lead, Message, TenantModel


class InboxThread(TenantModel):
    conversation = models.OneToOneField(Conversation, on_delete=models.CASCADE, related_name="inbox_thread")
    channel = models.CharField(max_length=20)
    thread_key = models.CharField(max_length=200)
    last_activity_at = models.DateTimeField(default=timezone.now)
    reminded_at = models.DateTimeField(null=True)
    opted_out_at = models.DateTimeField(null=True)
    lead = models.ForeignKey(Lead, on_delete=models.SET_NULL, null=True, related_name="+")

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company", "channel", "thread_key"], name="inbox_thread_channel_key")]
        indexes = TenantModel.Meta.indexes + [
            models.Index(fields=["company", "last_activity_at"], name="inbox_idle_candidate_idx"),
        ]


class InboxMessage(TenantModel):
    message = models.OneToOneField(Message, on_delete=models.CASCADE, related_name="inbox_meta")
    key = models.CharField(max_length=80)
    fingerprint = models.CharField(max_length=64, blank=True)
    delivery_job_id = models.UUIDField(null=True)
    visitor_ack_at = models.DateTimeField(null=True)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company", "key"], name="inbox_message_tenant_key")]


class InboxFile(TenantModel):
    message = models.ForeignKey(Message, on_delete=models.CASCADE, related_name="inbox_files")
    name = models.CharField(max_length=160)
    media_type = models.CharField(max_length=40)
    size = models.PositiveIntegerField()
    content = models.BinaryField(editable=False)


class InboxRead(TenantModel):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="inbox_reads")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    read_at = models.DateTimeField(default=timezone.now)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company", "conversation", "user"], name="inbox_read_per_operator")]


class InboxAction(TenantModel):
    conversation = models.ForeignKey(Conversation, on_delete=models.CASCADE, related_name="inbox_actions")
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    kind = models.CharField(max_length=24)
    previous_assignee = models.CharField(max_length=32, blank=True)
    next_assignee = models.CharField(max_length=32, blank=True)
    previous_state = models.CharField(max_length=12, blank=True)
    next_state = models.CharField(max_length=12, blank=True)
