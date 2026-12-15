from django.db import migrations

ALT = "Mit freundlichen Grüßen\n{firma}"
NEU = "Mit freundlichen Grüßen\n{benutzer}"


def unterschrift_benutzer(apps, schema_editor):
    """Mails werden vom Benutzer unterschrieben (Wunsch des Nutzers 15.12.2026): In gespeicherten Mailvorlagen wird nur
    die Standard-Schlussformel „Mit freundlichen Grüßen / {firma}“ am Textende ersetzt; eigene Texte bleiben unberührt.
    Die Vorlagen der Mahnstufen gelten auch für den Brief und bleiben bei der Firma."""
    Mailvorlage = apps.get_model("verkauf", "Mailvorlage")
    for vorlage in Mailvorlage.objects.exclude(art="MA"):
        text = vorlage.text.replace("\r\n", "\n").rstrip()
        if text.endswith(ALT):
            vorlage.text = text[:-len(ALT)] + NEU
            vorlage.save(update_fields=["text"])


def unterschrift_firma(apps, schema_editor):
    Mailvorlage = apps.get_model("verkauf", "Mailvorlage")
    for vorlage in Mailvorlage.objects.all():
        text = vorlage.text.replace("\r\n", "\n").rstrip()
        if text.endswith(NEU):
            vorlage.text = text[:-len(NEU)] + ALT
            vorlage.save(update_fields=["text"])


class Migration(migrations.Migration):

    dependencies = [
        ('verkauf', '0052_gruppe_wartet'),
    ]

    operations = [
        migrations.RunPython(unterschrift_benutzer, unterschrift_firma),
    ]
