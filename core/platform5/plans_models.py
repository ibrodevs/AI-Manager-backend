from django.conf import settings
from django.db import models

from ..models import TenantModel, UUIDModel


class PlanDefinition(UUIDModel):
    code = models.CharField(max_length=16,unique=True)


class PlanVersion(UUIDModel):
    plan = models.ForeignKey(PlanDefinition,on_delete=models.PROTECT)
    version = models.PositiveIntegerField()
    label = models.CharField(max_length=100)
    description = models.CharField(max_length=500,blank=True)
    limits = models.JSONField(default=dict)
    price_minor = models.PositiveIntegerField(null=True,blank=True)
    currency = models.CharField(max_length=3,blank=True)
    state = models.CharField(max_length=12,default="draft",choices=[(x,x) for x in ("draft","published","withdrawn")])
    author = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["plan","version"],name="plan_version_per_code"),
            models.CheckConstraint(condition=models.Q(version__gte=1),name="plan_nonzero_version"),
            models.CheckConstraint(condition=models.Q(state__in=["draft","published","withdrawn"]),name="plan_known_state"),
        ]


class CompanyPlanAccess(TenantModel):
    version = models.ForeignKey(PlanVersion,on_delete=models.PROTECT)
    revision = models.PositiveIntegerField(default=1)
    active = models.BooleanField(default=False)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["company"],name="company_current_plan_access"),
            models.CheckConstraint(condition=models.Q(ends_at__gt=models.F("starts_at")),name="plan_company_positive_period"),
        ]


class PlanAccessRevision(TenantModel):
    version = models.ForeignKey(PlanVersion,on_delete=models.PROTECT)
    revision = models.PositiveIntegerField()
    active = models.BooleanField()
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    reason = models.CharField(max_length=300)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.SET_NULL,null=True)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["company","revision"],name="plan_tenant_access_revision"),
            models.CheckConstraint(condition=models.Q(ends_at__gt=models.F("starts_at")),name="plan_revision_positive_period"),
        ]
