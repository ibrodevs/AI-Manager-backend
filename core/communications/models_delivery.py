from django.conf import settings
from django.db import models
from django.utils import timezone
from ..models import TenantModel


DELIVERY_STATES = ("queued", "processing", "saved", "accepted", "delivered", "retrying", "dead", "unknown", "blocked", "suppressed")


class DeliveryJob(TenantModel):
    kind = models.CharField(max_length=60)
    idempotency_key = models.CharField(max_length=180)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=16, default="queued", choices=[(x,x) for x in DELIVERY_STATES])
    attempts = models.PositiveSmallIntegerField(default=0)
    available_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)
    lease_until = models.DateTimeField(null=True)
    provider_ref = models.CharField(max_length=160, blank=True)
    result_code = models.CharField(max_length=80, blank=True)

    class Meta(TenantModel.Meta):
        indexes = TenantModel.Meta.indexes + [
            models.Index(fields=["company","status","available_at","created_at"],name="delivery_due_idx"),
        ]
        constraints = [
            models.UniqueConstraint(fields=["company","idempotency_key"],name="delivery_tenant_key"),
            models.CheckConstraint(condition=models.Q(status__in=DELIVERY_STATES),name="delivery_valid_state"),
            models.CheckConstraint(condition=models.Q(attempts__lte=5),name="delivery_max_attempts"),
            models.CheckConstraint(condition=(models.Q(status="processing",lease_until__isnull=False) |
                (~models.Q(status="processing") & models.Q(lease_until__isnull=True))),name="delivery_processing_lease"),
        ]


class DeliveryTransition(TenantModel):
    job = models.ForeignKey(DeliveryJob, on_delete=models.CASCADE)
    status = models.CharField(max_length=16, choices=[(x,x) for x in DELIVERY_STATES])
    detail = models.CharField(max_length=80, blank=True)
    attempt = models.PositiveSmallIntegerField(default=0)


class NotificationRule(TenantModel):
    event = models.CharField(max_length=45)
    enabled = models.BooleanField(default=True)
    channels = models.JSONField(default=list)
    roles = models.JSONField(default=list)
    recipient_ids = models.JSONField(default=list)
    title = models.CharField(max_length=160)
    body = models.CharField(max_length=1000)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["company","event"],name="notification_rule_company_event"),
        ]


class CommunicationsWorkerHeartbeat(models.Model):
    name = models.CharField(max_length=30, primary_key=True)
    checked_at = models.DateTimeField()
    failed_count = models.PositiveIntegerField(default=0)
    processed_count = models.PositiveIntegerField(default=0)
