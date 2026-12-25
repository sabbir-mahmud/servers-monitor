"""Status pages were removed as a feature: drop their tables."""

from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("monitors", "0007_status_pages")]

    operations = [migrations.DeleteModel(name="StatusPage")]
