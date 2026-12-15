from pathlib import Path

from django.core.files.base import ContentFile
from django.db import migrations

LOGOS = Path(__file__).resolve().parent.parent / "logos"
# Auftrag des Nutzers 15.12.2026: Logos von den Firmenseiten und Inhaber je Mandant einspielen (Visitenkarte der E-Mails).
# Kurzname beginnt mit …: (Logodatei, Inhaber)
VORGABEN = {"OKAY": ("okay.jpg", "Oguz Özdemir"), "ZONE": ("zone.jpg", "Selma Kuvvet")}


def einspielen(apps, schema_editor):
    """Füllt nur leere Angaben: ein schon hochgeladenes Logo oder ein eingetragener Inhaber bleibt unverändert."""
    Mandant = apps.get_model("kern", "Mandant")
    for mandant in Mandant.objects.all():
        for anfang, (datei, inhaber) in VORGABEN.items():
            if not mandant.kurzname.upper().startswith(anfang):
                continue
            felder = []
            if not mandant.inhaber:
                mandant.inhaber = inhaber
                felder.append("inhaber")
            quelle = LOGOS / datei
            if not mandant.logo and quelle.exists():
                mandant.logo.save(f"{anfang.lower()}_logo.jpg", ContentFile(quelle.read_bytes()), save=False)
                felder.append("logo")
            if felder:
                mandant.save(update_fields=felder)


class Migration(migrations.Migration):

    dependencies = [
        ("kern", "0015_mandant_mailfuss"),
    ]

    operations = [
        migrations.RunPython(einspielen, migrations.RunPython.noop),
    ]
