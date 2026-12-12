from django.conf import settings
from django.db import migrations, models
from django.db.models import deletion


class Migration(migrations.Migration):
    dependencies = [("core", "0020_organization_directory")]
    operations = [migrations.CreateModel(name="GoogleIdentity", fields=[
        ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
        ("subject", models.CharField(max_length=255, unique=True)),
        ("user", models.OneToOneField(on_delete=deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
    ])]
