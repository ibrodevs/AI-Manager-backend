"""Thin additive CRM metadata on existing tenant objects."""
from django.conf import settings
from django.db import models

from .models import Contact, Lead, TenantModel


class CRMContactProfile(TenantModel):
    contact = models.OneToOneField(Contact, on_delete=models.CASCADE, related_name="crm_profile")
    email = models.EmailField(blank=True)
    source = models.CharField(max_length=24, default="manual")
    assignee = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    archived_at = models.DateTimeField(null=True)
    merged_into = models.ForeignKey(Contact, on_delete=models.PROTECT, null=True, related_name="crm_absorptions")

    class Meta(TenantModel.Meta):
        indexes = TenantModel.Meta.indexes + [
            models.Index(fields=["company", "email"], name="crm_profile_email_idx"),
            models.Index(fields=["company", "archived_at"], name="crm_contact_archive_idx"),
        ]


class CRMContactNote(TenantModel):
    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name="crm_notes")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    text = models.TextField()


class CRMLeadWorkflow(TenantModel):
    lead = models.OneToOneField(Lead, on_delete=models.CASCADE, related_name="crm_workflow")
    stage = models.CharField(max_length=24)
    # Record the legacy status at which this state applies. Older integration
    # writes are recognised rather than being masked by stale metadata.
    legacy_status = models.CharField(max_length=20)


class CRMLeadFile(TenantModel):
    lead = models.ForeignKey(Lead, on_delete=models.CASCADE, related_name="crm_files")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    name = models.CharField(max_length=160)
    media_type = models.CharField(max_length=24)
    content = models.BinaryField(editable=False)


class CRMStatusConfig(TenantModel):
    labels = models.JSONField(default=dict)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company"], name="crm_one_status_config")]
