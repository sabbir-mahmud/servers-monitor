"""The REST API and Prometheus export were removed: machines and the dashboard talk only
through the relay. Drop the token table (if this database ever had it), its permissions and
the old migration records, so nothing is left orphaned.

Irreversible on purpose: tokens are useless without the API. Back up first if you need them.
"""

from django.db import migrations

TABLE = "api_apitoken"


def drop(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        if TABLE in schema_editor.connection.introspection.table_names(cursor):
            cursor.execute(f"DROP TABLE {schema_editor.quote_name(TABLE)}")
        cursor.execute("DELETE FROM django_migrations WHERE app = %s", ["api"])
    ContentType = apps.get_model("contenttypes", "ContentType")
    ContentType.objects.filter(app_label="api").delete()  # cascades to permissions


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0003_drop_status_pages"),
        ("contenttypes", "0002_remove_content_type_name"),
        ("auth", "0012_alter_user_first_name_max_length"),
    ]

    operations = [migrations.RunPython(drop, migrations.RunPython.noop, elidable=True)]
