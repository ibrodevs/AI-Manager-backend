import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class VerifiedContact(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    channel = models.CharField(max_length=5)
    value = models.CharField(max_length=254)
    verified_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["channel", "value"], name="identity_unique_contact"),
            models.UniqueConstraint(fields=["user", "channel"], name="identity_one_contact"),
        ]


class AccountProfile(models.Model):
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True)
    display_name = models.CharField(max_length=120, blank=True)
    language = models.CharField(max_length=2, default="ru")
    notifications = models.BooleanField(default=True)
    photo = models.BinaryField(default=bytes, editable=False)
    terms_version = models.CharField(max_length=40, blank=True)
    terms_accepted_at = models.DateTimeField(null=True)
    admin_session_epoch = models.PositiveBigIntegerField(default=0, editable=False)


class IdentityChallenge(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    purpose = models.CharField(max_length=20)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True)
    channel = models.CharField(max_length=5, blank=True)
    destination = models.CharField(max_length=254, blank=True)
    code_hash = models.CharField(max_length=64, blank=True)
    payload = models.JSONField(default=dict)
    expires_at = models.DateTimeField(db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    consumed_at = models.DateTimeField(null=True)


class IdentityRate(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    expires_at = models.DateTimeField(db_index=True)
