from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion

import apps.werkstatt.models
import apps.werkstatt.speicher


class Migration(migrations.Migration):

    dependencies = [
        ("werkstatt", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="reparatur",
            name="status_am",
            field=models.DateField(blank=True, editable=False, null=True, verbose_name="Status seit"),
        ),
        # erst ohne Eindeutigkeit: 0003 füllt die vorhandenen Aufträge, 0004 macht das Feld eindeutig
        migrations.AddField(
            model_name="reparatur",
            name="status_token",
            field=models.CharField(editable=False, max_length=64, null=True, verbose_name="Statuslink-Token"),
        ),
        migrations.AddField(
            model_name="reparatur",
            name="kv_betrag",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True, verbose_name="Kostenvoranschlag netto"),
        ),
        migrations.AddField(
            model_name="reparatur",
            name="kv_datum",
            field=models.DateField(blank=True, null=True, verbose_name="Kostenvoranschlag vom"),
        ),
        migrations.AddField(
            model_name="reparatur",
            name="kv_freigabe",
            field=models.CharField(blank=True, choices=[("offen", "offen"), ("freigegeben", "freigegeben"), ("abgelehnt", "abgelehnt")], max_length=12, verbose_name="Freigabe durch den Kunden"),
        ),
        migrations.AddField(
            model_name="reparatur",
            name="kv_freigabe_am",
            field=models.DateField(blank=True, null=True, verbose_name="Freigabe-Datum"),
        ),
        migrations.AddField(
            model_name="reparatur",
            name="kv_notiz",
            field=models.CharField(blank=True, max_length=200, verbose_name="Notiz zur Freigabe"),
        ),
        migrations.CreateModel(
            name="ReparaturFoto",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("angelegt_am", models.DateTimeField(auto_now_add=True, verbose_name="angelegt am")),
                ("geaendert_am", models.DateTimeField(auto_now=True, verbose_name="letzte Änderung")),
                ("geaendert_von", models.ForeignKey(blank=True, editable=False, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL, verbose_name="geändert von")),
                ("bild", models.ImageField(max_length=255, storage=apps.werkstatt.speicher.foto_speicher, upload_to=apps.werkstatt.models.foto_pfad, verbose_name="Foto")),
                ("vorschau", models.ImageField(editable=False, max_length=255, storage=apps.werkstatt.speicher.foto_speicher, upload_to=apps.werkstatt.models.foto_vorschau_pfad, verbose_name="Vorschaubild")),
                ("hochgeladen_von", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to=settings.AUTH_USER_MODEL)),
                ("reparatur", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="fotos", to="werkstatt.reparatur")),
            ],
            options={
                "verbose_name": "Reparaturfoto",
                "verbose_name_plural": "Reparaturfotos",
                "ordering": ["id"],
            },
        ),
    ]
