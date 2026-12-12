from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0021_google_identity")]

    operations = [
        migrations.AddField(
            model_name="accountprofile",
            name="admin_session_epoch",
            field=models.PositiveBigIntegerField(default=0, editable=False),
        ),
    ]
