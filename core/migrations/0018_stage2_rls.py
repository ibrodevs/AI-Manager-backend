from django.db import migrations


# These tables are added by core migration 0017. Existing tenant policies are
# untouched so older role/voice/workers keep their narrowly scoped lookups.
NEW_TENANT_MODELS = ("CompanyLogo", "OwnershipTransfer")


def install(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    condition = "company_id = NULLIF(current_setting('app.company_id', true), '')::uuid"
    q = schema_editor.quote_name
    with schema_editor.connection.cursor() as cursor:
        for model in NEW_TENANT_MODELS:
            table = q(apps.get_model("core", model)._meta.db_table)
            cursor.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
            cursor.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
            cursor.execute(
                f"CREATE POLICY tenant_isolation ON {table} USING ({condition}) WITH CHECK ({condition})"
            )


def uninstall(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    q = schema_editor.quote_name
    with schema_editor.connection.cursor() as cursor:
        for model in NEW_TENANT_MODELS:
            table = q(apps.get_model("core", model)._meta.db_table)
            cursor.execute(f"DROP POLICY tenant_isolation ON {table}")
            cursor.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
            cursor.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


class Migration(migrations.Migration):
    dependencies = [("core", "0017_organization")]
    operations = [migrations.RunPython(install, uninstall)]
