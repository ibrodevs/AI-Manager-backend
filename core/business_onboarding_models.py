from django.conf import settings
from django.db import models

from .models import TenantModel


class BusinessOnboarding(TenantModel):
    current_step = models.PositiveSmallIntegerField(default=1)
    revision = models.PositiveIntegerField(default=0)
    connection_plan = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)
    submitted_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["company"], name="one_business_onboarding"),
            models.CheckConstraint(condition=models.Q(current_step__gte=1, current_step__lte=12), name="onboarding_step_1_to_12"),
        ]


class AssistantConfigurationVersion(TenantModel):
    version = models.PositiveIntegerField()
    configuration = models.JSONField(default=dict)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["company", "version"], name="assistant_configuration_version"),
        ]
