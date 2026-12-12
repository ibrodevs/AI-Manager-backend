"""Widget configuration and scoped browser credentials. No operator tokens."""
import uuid
from django.db import models
from ..models import TenantModel


class WidgetLocator(models.Model):
    """ID-only public routing directory; embed UUID is deliberately non-secret."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    tenant_key = models.UUIDField(db_index=True)


class WidgetInstallation(TenantModel):
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    enabled = models.BooleanField(default=False)
    origins = models.JSONField(default=list)
    name = models.CharField(max_length=80, default="Чат с компанией")
    greeting = models.CharField(max_length=350, default="Здравствуйте! Чем можем помочь?")
    primary_color = models.CharField(max_length=7, default="#2458ae")
    show_logo = models.BooleanField(default=False)
    privacy_url = models.URLField(max_length=360, blank=True)
    fallback_text = models.CharField(max_length=300, blank=True)
    operator_until = models.DateTimeField(null=True, blank=True)

    class Meta(TenantModel.Meta):
        constraints = [models.UniqueConstraint(fields=["company"], name="widget_installation_company")]


class WidgetVisitor(TenantModel):
    installation = models.ForeignKey(WidgetInstallation, on_delete=models.PROTECT)
    conversation = models.OneToOneField("core.Conversation", on_delete=models.CASCADE, related_name="widget_visitor")
    origin = models.CharField(max_length=260)
    capability_hash = models.CharField(max_length=64, unique=True)
    consent_version = models.CharField(max_length=24)
    consented_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantModel.Meta):
        indexes = TenantModel.Meta.indexes + [models.Index(fields=["company", "installation", "expires_at"], name="widget_visitor_scope_exp")]
