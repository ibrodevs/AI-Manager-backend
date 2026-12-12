from django.conf import settings
from django.db import models


class GoogleIdentity(models.Model):
    """Google's immutable sub, never an email address, identifies this login."""
    subject = models.CharField(max_length=255, unique=True)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
