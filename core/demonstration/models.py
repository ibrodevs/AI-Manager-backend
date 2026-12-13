from django.db import models

from core.models import TenantModel, UUIDModel


class DemoTemplate(models.Model):
    slug = models.SlugField(primary_key=True, max_length=24)
    version = models.PositiveIntegerField(default=1)
    content = models.JSONField(default=dict)


class DemoSession(UUIDModel):
    # Anonymous sandbox, never a Company, Contact, Lead or Appointment. No real-company key.
    token_digest = models.CharField(max_length=64, unique=True)
    code_digest = models.CharField(max_length=64, unique=True, null=True)
    result_digest = models.CharField(max_length=64, unique=True, null=True)
    mode = models.CharField(max_length=16)
    role = models.CharField(max_length=24)
    template = models.JSONField(default=dict)
    expires_at = models.DateTimeField(db_index=True)
    state = models.CharField(max_length=10, default="active")
    source_origin = models.CharField(max_length=254, blank=True)
    source_authorized_at = models.DateTimeField(null=True)
    review_status = models.CharField(max_length=16, default="not_requested")
    review_version = models.PositiveIntegerField(default=1)
    review_fields = models.JSONField(default=dict)
    reviewed_at = models.DateTimeField(null=True)
    transferred_at = models.DateTimeField(null=True)
    result_status = models.CharField(max_length=16, default="not_requested")
    result_consent_at = models.DateTimeField(null=True)
    lead = models.JSONField(null=True)
    booking = models.JSONField(null=True)
    history = models.JSONField(default=list)
    requests = models.JSONField(default=dict)


class DemoQuota(models.Model):
    # Aggregate, anonymous hourly counter. Locked on the primary DB, not a cache quota.
    window = models.DateTimeField(primary_key=True)
    created = models.PositiveIntegerField(default=0)


class DemoTransfer(TenantModel):
    # The only production-tenant artifact from this domain; normal tenant isolation applies.
    # No FK or entitlement to read the anonymous session from a company.
    demo_id = models.UUIDField()
    imported_fields = models.JSONField(default=list)
    skipped_fields = models.JSONField(default=list)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company", "demo_id"], name="demo_one_transfer_per_company")]
