from django.db import migrations


def status_nachziehen(apps, schema_editor):
    """Bestellungen, deren Wareneingang gebucht wurde, solange sie noch Entwurf waren, standen danach als „bestellt“
    bzw. „nicht abgeschlossen“ unter „Offene“. Status aus den Liefermengen neu setzen; es wird nichts gelöscht."""
    Bestellung = apps.get_model("einkauf", "Bestellung")
    BestellPosition = apps.get_model("einkauf", "BestellPosition")
    ids = BestellPosition.objects.filter(geliefert__gt=0, bestellung__status__in=["entwurf", "bestellt"]).values_list(
        "bestellung_id", flat=True).distinct()
    for b in Bestellung.objects.filter(pk__in=list(ids)):
        positionen = list(BestellPosition.objects.filter(bestellung=b))
        neu = "geliefert" if all(p.menge - p.geliefert <= 0 for p in positionen) else "teil"
        Bestellung.objects.filter(pk=b.pk).update(status=neu)


class Migration(migrations.Migration):
    dependencies = [("einkauf", "0030_lieferantenzahlung_bank")]
    operations = [migrations.RunPython(status_nachziehen, migrations.RunPython.noop)]
