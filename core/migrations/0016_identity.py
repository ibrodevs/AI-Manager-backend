import uuid

from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
from django.utils import timezone


class Migration(migrations.Migration):
    dependencies = [("core", "0015_phonenumber_forwarding_operator_and_more")]

    operations = [
        migrations.AddField("accesssession", "mfa_verified_at", models.DateTimeField(null=True)),
        migrations.AddField("accesssession", "refresh_hash", models.CharField(max_length=64, null=True, unique=True)),
        migrations.AddField("accesssession", "refresh_expires_at", models.DateTimeField(null=True)),
        migrations.AddField("accesssession", "family_started_at", models.DateTimeField(null=True)),
        migrations.AddField("accesssession", "family_id", models.UUIDField(db_index=True, null=True)),
        migrations.CreateModel(
            name="VerifiedContact",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("channel", models.CharField(max_length=5)),
                ("value", models.CharField(max_length=254)),
                ("verified_at", models.DateTimeField(default=timezone.now)),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={"constraints":[
                models.UniqueConstraint(fields=("channel","value"), name="identity_unique_contact"),
                models.UniqueConstraint(fields=("user","channel"), name="identity_one_contact"),
            ]},
        ),
        migrations.CreateModel(
            name="AccountProfile",
            fields=[
                ("user", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, primary_key=True, serialize=False, to=settings.AUTH_USER_MODEL)),
                ("display_name", models.CharField(blank=True, max_length=120)),
                ("language", models.CharField(default="ru", max_length=2)),
                ("notifications", models.BooleanField(default=True)),
                ("photo", models.BinaryField(default=bytes, editable=False)),
                ("terms_version", models.CharField(blank=True, max_length=40)),
                ("terms_accepted_at", models.DateTimeField(null=True)),
            ],
        ),
        migrations.CreateModel(
            name="IdentityChallenge",
            fields=[
                ("id", models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ("purpose", models.CharField(max_length=20)),
                ("channel", models.CharField(blank=True, max_length=5)),
                ("destination", models.CharField(blank=True, max_length=254)),
                ("code_hash", models.CharField(blank=True, max_length=64)),
                ("payload", models.JSONField(default=dict)),
                ("expires_at", models.DateTimeField(db_index=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("consumed_at", models.DateTimeField(null=True)),
                ("user", models.ForeignKey(null=True, on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name="IdentityRate",
            fields=[
                ("key", models.CharField(max_length=64, primary_key=True, serialize=False)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("expires_at", models.DateTimeField(db_index=True)),
            ],
        ),
    ]
