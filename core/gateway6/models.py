"""Stored authorization, idempotency and metadata-only gateway records."""
from django.conf import settings
from django.db import models
from django.db.models import Q

from ..models import TenantModel


class GatewayTenantPolicy(TenantModel):
    synthetic_enabled = models.BooleanField(default=False)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=("company",), name="gateway_policy_per_company")]


class GatewayConsent(TenantModel):
    conversation = models.ForeignKey("core.Conversation", on_delete=models.CASCADE, null=True)
    granted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    allow_create_dialog = models.BooleanField(default=False)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=("company", "conversation"), name="gateway_consent_per_dialog"),
            models.CheckConstraint(condition=Q(conversation__isnull=False) | Q(allow_create_dialog=True),
                                   name="gateway_consent_requires_dialog_or_grant"),
        ]


class GatewaySession(TenantModel):
    conversation = models.ForeignKey("core.Conversation", on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    auth_session = models.ForeignKey("core.AccessSession", on_delete=models.SET_NULL, null=True)
    expires_at = models.DateTimeField()

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=("company", "conversation"), name="gateway_one_session_per_dialog")]


class GatewayCall(TenantModel):
    session = models.ForeignKey(GatewaySession, on_delete=models.CASCADE)
    key_tag = models.CharField(max_length=64)
    operation = models.CharField(max_length=45)
    arguments_tag = models.CharField(max_length=64)
    # Replay material is encrypted, bounded, and never returned from audit APIs.
    result_sealed = models.TextField()
    result_size = models.PositiveIntegerField()

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=("company", "session", "key_tag"), name="gateway_unique_mutation"),
            models.CheckConstraint(condition=Q(result_size__lte=32768), name="gateway_result_size_bounded"),
        ]


class GatewayAudit(TenantModel):
    session = models.ForeignKey(GatewaySession, on_delete=models.SET_NULL, null=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)
    operation = models.CharField(max_length=45)
    status = models.CharField(max_length=12, choices=(("succeeded", "succeeded"), ("replayed", "replayed"), ("rejected", "rejected")))
    code = models.CharField(max_length=45, blank=True)
    duration_ms = models.PositiveIntegerField(default=0)
