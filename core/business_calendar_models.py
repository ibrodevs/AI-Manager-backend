from django.db import models
from django.db.models import Q

from .models import TenantModel


class CalendarException(TenantModel):
    """A civil-day replacement schedule; [] closes the entire scope."""
    resource = models.ForeignKey("core.Resource", on_delete=models.PROTECT, null=True, blank=True)
    branch = models.ForeignKey("core.Branch", on_delete=models.PROTECT, null=True, blank=True)
    day = models.DateField()
    windows = models.JSONField(default=list)
    label = models.CharField(max_length=100, blank=True)

    class Meta(TenantModel.Meta):
        constraints = [
            models.CheckConstraint(
                condition=Q(resource__isnull=False, branch__isnull=True) |
                          Q(resource__isnull=True, branch__isnull=False),
                name="calendar_exception_one_scope",
            ),
            models.UniqueConstraint(
                fields=["company", "resource", "day"], condition=Q(resource__isnull=False),
                name="calendar_exception_resource_day",
            ),
            models.UniqueConstraint(
                fields=["company", "branch", "day"], condition=Q(branch__isnull=False),
                name="calendar_exception_branch_day",
            ),
        ]


class CalendarPolicy(TenantModel):
    company = models.OneToOneField("core.Company", on_delete=models.CASCADE)
    buffer_before_min = models.PositiveSmallIntegerField(default=0)
    buffer_after_min = models.PositiveSmallIntegerField(default=0)
    change_notice_min = models.PositiveSmallIntegerField(default=0)
