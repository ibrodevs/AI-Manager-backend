"""Tenant-scoped assets and one-use privileged workflow state."""
from django.db import models

from .models import Company, Membership, TenantModel


class CompanyLogo(TenantModel):
    content = models.BinaryField(editable=False)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["company"], name="company_one_logo"),
        ]


class OwnershipTransfer(TenantModel):
    old_owner = models.ForeignKey(Membership, on_delete=models.PROTECT, related_name="+")
    next_owner = models.ForeignKey(Membership, on_delete=models.PROTECT, related_name="+")
    token_hash = models.CharField(max_length=64, unique=True)
    confirmed_email = models.EmailField()
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True)

    class Meta(TenantModel.Meta):
        indexes = TenantModel.Meta.indexes + [
            models.Index(fields=["company", "old_owner", "expires_at"], name="core_ownership_pending_idx"),
        ]



class Organization(TenantModel):
    """Directory and future enterprise billing anchor; not an access grant."""
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name="+")
    name = models.CharField(max_length=160)

    class Meta(TenantModel.Meta):
        constraints = [
            models.UniqueConstraint(fields=["company"], name="unique_organization_anchor"),
        ]
