from django.db import migrations, models


class Migration(migrations.Migration):
    """Haken „ohne HstNr“ heißt „ohne Lieferantenupdate“ (Wunsch des Nutzers 06.12.2026); gesetzte Haken bleiben erhalten."""

    dependencies = [("stammdaten", "0037_artikel_ohne_hstnr")]

    operations = [
        migrations.RenameField("artikel", "ohne_hstnr", "ohne_lieferantenupdate"),
        migrations.AlterField(
            model_name="artikel", name="ohne_lieferantenupdate",
            field=models.BooleanField(default=False, verbose_name="ohne Lieferantenupdate", help_text='Unabhängig von den Lieferanten: wwok nimmt den Artikel nie automatisch offline; online und offline nur von Hand (z. B. Windows, Office, Server-Lizenzen).'),
        ),
    ]
