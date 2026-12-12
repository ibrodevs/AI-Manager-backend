from django.db import migrations


def provision_departments(apps, schema_editor):
    Group = apps.get_model("auth", "Group")
    for role in ("sales", "moderator", "support", "finance", "engineer"):
        Group.objects.using(schema_editor.connection.alias).get_or_create(name="allmanager.platform." + role)


class Migration(migrations.Migration):
    dependencies = [("core", "0018_stage2_rls"), ("auth", "0012_alter_user_first_name_max_length")]
    # Rolling back code never deletes existing grants or users.
    operations = [migrations.RunPython(provision_departments, migrations.RunPython.noop)]
