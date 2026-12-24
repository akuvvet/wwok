import secrets

from django.db import migrations


def fuellen(apps, schema_editor):
    """Vorhandene Aufträge bekommen je ein eigenes Token (nur leere Felder, nichts wird überschrieben)."""
    Reparatur = apps.get_model("werkstatt", "Reparatur")
    for pk in list(Reparatur.objects.filter(status_token__isnull=True).values_list("pk", flat=True)):
        Reparatur.objects.filter(pk=pk).update(status_token=secrets.token_urlsafe(32))


class Migration(migrations.Migration):

    dependencies = [("werkstatt", "0002_fotos_statuslink_kostenvoranschlag")]

    operations = [migrations.RunPython(fuellen, migrations.RunPython.noop)]
