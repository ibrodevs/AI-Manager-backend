from django.conf import settings
from django.db import models
from core.models import TenantModel

class ModerationQueue(models.Model):
    """Bounded internal queue locator: no business text, contacts or published materials."""
    company = models.OneToOneField('core.Company', primary_key=True, on_delete=models.CASCADE)
    state = models.CharField(max_length=24, default='queued', db_index=True)
    revision = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

class ModerationReviewEvent(TenantModel):
    """Only the selected company can read the immutable review history."""
    event = models.CharField(max_length=24)
    state = models.CharField(max_length=24)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL)
    actor_label = models.CharField(max_length=150)
    note = models.CharField(max_length=1500, blank=True)
    checklist = models.JSONField(default=dict)
    knowledge_version = models.PositiveIntegerField(null=True)
    submitted_material = models.JSONField(default=dict)
    submission_digest = models.CharField(max_length=64,blank=True)
    revision = models.PositiveIntegerField()

    class Meta(TenantModel.Meta):
        constraints=[models.UniqueConstraint(fields=['company','revision'],name='one_moderation_review_revision')]
