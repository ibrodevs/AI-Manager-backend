"""Add a separate, tenant-scoped organization directory; do not group tenants."""
import uuid

from django.db import migrations, models
from django.db.models import deletion
import django.utils.timezone


POLICY = "company_id = NULLIF(current_setting('app.company_id',true),'')::uuid"


def seed_directories(apps, editor):
    Company = apps.get_model("core", "Company")
    Organization = apps.get_model("core", "Organization")
    db = editor.connection.alias
    postgres = editor.connection.vendor == "postgresql"
    if postgres:
        with editor.connection.cursor() as cur:
            cur.execute("ALTER TABLE core_organization ENABLE ROW LEVEL SECURITY")
            cur.execute("ALTER TABLE core_organization FORCE ROW LEVEL SECURITY")
            cur.execute(f"CREATE POLICY tenant_isolation ON core_organization USING ({POLICY}) WITH CHECK ({POLICY})")
            # Company already has an explicit platform_admin policy; this
            # transaction-local switch is used only by the migration, never a tenant request.
            cur.execute("SELECT set_config('app.platform_admin', 'true', true)")
    for company in Company.objects.using(db).only("pk", "name").order_by("pk").iterator(chunk_size=500):
        if postgres:
            with editor.connection.cursor() as cur:
                cur.execute("SELECT set_config('app.company_id', %s, true)", [str(company.pk)])
        root, _ = Organization.objects.using(db).get_or_create(company_id=company.pk, defaults={"name": company.name})
        Company.objects.using(db).filter(pk=company.pk).update(organization_id=root.pk)
    if postgres:
        with editor.connection.cursor() as cur:
            cur.execute("SELECT set_config('app.company_id', '', true)")
            cur.execute("SELECT set_config('app.platform_admin', 'false', true)")


def remove_policy(apps, editor):
    if editor.connection.vendor == "postgresql":
        with editor.connection.cursor() as cur:
            cur.execute("DROP POLICY tenant_isolation ON core_organization")
            cur.execute("ALTER TABLE core_organization NO FORCE ROW LEVEL SECURITY")
            cur.execute("ALTER TABLE core_organization DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [("core", "0019_platform_departments")]
    operations = [
        migrations.CreateModel(
            name="Organization",
            fields=[
                ("id", models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now, editable=False)),
                ("name", models.CharField(max_length=160)),
                ("company", models.ForeignKey(on_delete=deletion.CASCADE, related_name="+", to="core.company")),
            ],
            options={
                "indexes": [models.Index(fields=["company", "created_at"], name="core_organi_company_1f9139_idx")],
                "constraints": [models.UniqueConstraint(fields=("company",), name="unique_organization_anchor")],
            },
        ),
        migrations.AddField(
            model_name="company", name="organization",
            field=models.ForeignKey(blank=True, null=True, on_delete=deletion.PROTECT, related_name="companies", to="core.organization"),
        ),
        migrations.AddField(
            model_name="membership", name="display_name",
            field=models.CharField(blank=True, max_length=120),
        ),
        migrations.RunPython(seed_directories, remove_policy),
    ]
