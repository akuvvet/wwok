from django.core.management.base import BaseCommand

from apps.shop import katalog, services
from apps.shop.models import Shop, SyncProtokoll
from apps.shop.shopware import ShopFehler


class Command(BaseCommand):
    help = ("Gleicht alle aktiven Shops ab: neue Bestellungen holen und Bestände/Preise melden. "
            "Gedacht für einen Cron-Aufruf alle paar Minuten.")

    def add_arguments(self, parser):
        parser.add_argument("--nur-bestellungen", action="store_true")
        parser.add_argument("--nur-bestand", action="store_true")
        parser.add_argument("--alle", action="store_true", help="beim Bestandsabgleich alle Artikel senden, nicht nur Änderungen")

    def handle(self, nur_bestellungen=False, nur_bestand=False, alle=False, **opts):
        if not nur_bestellungen:  # Komplettsysteme vor dem Bestandsabgleich prüfen: ausgefallene Komponenten ersetzen
            from apps.stammdaten.systeme import alle_zusammenstellen
            for v, e in alle_zusammenstellen():
                self.stdout.write(f"System {v.name}: {e['meldung']}")
            # Gruppen „alles oder nichts“ neu verteilen (fängt Änderungen ohne Signal ab, z. B. Sammelaktualisierungen)
            from apps.kern.models import Mandant
            from apps.lager.models import gruppen_reservierung
            for m in Mandant.objects.all():
                gruppen_reservierung(m)
        for shop in Shop.objects.filter(aktiv=True):
            try:
                if not nur_bestand:
                    e = services.bestellungen_abrufen(shop)
                    self.stdout.write(f"{shop}: {e['neu']} neue Bestellung(en), {e['bekannt']} bekannt" + (f", FEHLER: {e['fehler']}" if e["fehler"] else ""))
                if not nur_bestellungen:
                    e = services.abgleichen(shop, alle=alle)
                    self.stdout.write(f"{shop}: {e['gesendet']} Artikel gesendet")
                    if services.artikeldaten_faellig(shop):
                        self.stdout.write(f"{shop}: {services.artikeldaten_meldung(services.artikeldaten_senden(shop))}")
                    if katalog.katalog_faellig(shop):
                        self.stdout.write(f"{shop}: {katalog.katalog_meldung(katalog.katalog_abgleichen(shop))}")
            except ShopFehler as fehler:
                self.stderr.write(f"{shop}: {fehler}")
            except Exception as fehler:  # ein Fehler in einem Shop hält die anderen nicht auf
                SyncProtokoll.objects.create(shop=shop, art="fehler", erfolgreich=False, meldung=f"Abbruch: {fehler!r}"[:500])
                self.stderr.write(f"{shop}: Abbruch: {fehler!r}")
