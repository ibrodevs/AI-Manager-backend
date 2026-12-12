"""Additive company lifecycle, team audit state and private assets."""
import uuid

from django.db import migrations, models
from django.db.models import deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [("core", "0016_identity")]

    operations = [
        migrations.AddField("company", "country", models.CharField(max_length=2, blank=True)),
        migrations.AddField("company", "contact_email", models.EmailField(blank=True)),
        migrations.AddField("company", "contact_phone", models.CharField(max_length=20, blank=True)),
        migrations.AddField("company", "hours", models.JSONField(default=dict)),
        migrations.AddField("company", "settings", models.JSONField(default=dict)),
        migrations.AddField("company", "archived_at", models.DateTimeField(null=True, blank=True)),
        migrations.AddField("company", "status_before_archive", models.CharField(max_length=20, blank=True)),
        migrations.AddField("company", "deletion_requested_at", models.DateTimeField(null=True, blank=True)),
        migrations.AddField("branch", "email", models.EmailField(blank=True)),
        migrations.AddField("branch", "archived_at", models.DateTimeField(null=True, blank=True)),
        migrations.AddField("membership", "service_ids", models.JSONField(default=list)),
        migrations.AddField("membership", "hours", models.JSONField(default=dict)),
        migrations.AddField("membership", "removed_at", models.DateTimeField(null=True, blank=True)),
        migrations.AddField("invitation", "revoked_at", models.DateTimeField(null=True, blank=True)),
        migrations.AddField("invitation", "branch_ids", models.JSONField(default=list)),
        migrations.AddField("invitation", "delivery", models.CharField(max_length=16, default="unavailable")),
        migrations.AddIndex("invitation", models.Index(fields=["company", "email", "expires_at"], name="core_invitation_pending_idx")),
        migrations.CreateModel(
            name="CompanyLogo",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("content", models.BinaryField(editable=False)),
                ("company", models.ForeignKey(on_delete=deletion.CASCADE, to="core.company")),
            ],
            options={
                "indexes": [models.Index(fields=["company", "created_at"], name="core_compan_company_c7c261_idx")],
                "constraints": [models.UniqueConstraint(fields=["company"], name="company_one_logo")],
            },
        ),
        migrations.CreateModel(
            name="OwnershipTransfer",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("token_hash", models.CharField(max_length=64, unique=True)),
                ("confirmed_email", models.EmailField()),
                ("expires_at", models.DateTimeField()),
                ("consumed_at", models.DateTimeField(null=True)),
                ("old_owner", models.ForeignKey(on_delete=deletion.PROTECT, related_name="+", to="core.membership")),
                ("next_owner", models.ForeignKey(on_delete=deletion.PROTECT, related_name="+", to="core.membership")),
                ("company", models.ForeignKey(on_delete=deletion.CASCADE, to="core.company")),
            ],
            options={
                "indexes": [
                    models.Index(fields=["company", "created_at"], name="core_owners_company_b3ec8d_idx"),
                    models.Index(fields=["company", "old_owner", "expires_at"], name="core_ownership_pending_idx"),
                ],
            },
        ),
    ]
