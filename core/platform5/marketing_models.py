import uuid

from django.db import models


class PublicRequest(models.Model):
    """Platform-owned enquiry; never attached to or visible in a customer tenant."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=24)
    source = models.CharField(max_length=24)
    contact_email = models.EmailField(max_length=254)
    name = models.CharField(max_length=100)
    company_name = models.CharField(max_length=140, blank=True)
    utm = models.JSONField(default=dict)
    consent_version = models.CharField(max_length=40)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        app_label = "core"
        ordering = ("-created_at", "-id")
