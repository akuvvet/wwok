from django.core.management.base import BaseCommand

from apps.einkauf import ohne_quelle


class Command(BaseCommand):
    help = ("Zeigt Online-Artikel (Typ A), die kein Lieferant in seiner Preisliste führt (weder verknüpft noch mit derselben "
            "Herstellernummer), ohne eigenen Bestand und ohne Haken „ohne Lieferantenupdate“. Mit --ausfuehren wird „online“ entfernt und "
            "„nicht aktiv“ gesetzt; der Shopabgleich setzt sie dann im Shop inaktiv.")

    def add_arguments(self, parser):
        parser.add_argument("--ausfuehren", action="store_true", help="wirklich abschalten (ohne: nur Vorschau)")

    def handle(self, ausfuehren=False, **opts):
        ok, grund = ohne_quelle.preislisten_aktuell()
        if not ok:
            self.stdout.write(f"ACHTUNG: {grund} – das Ergebnis kann zu viele Artikel enthalten.")
        liste = ohne_quelle.kandidaten()
        for a in liste:
            self.stdout.write(f"{a.nummer:>10}  HNR {a.herstellernummer or '–':30}  {a.bezeichnung[:70]}")
        if not ausfuehren:
            self.stdout.write(f"{len(liste)} Artikel würden abgeschaltet (Vorschau). Ausnahmen mit Haken „ohne Lieferantenupdate“ in der "
                              "Artikelmaske; abschalten mit --ausfuehren.")
            return
        self.stdout.write(f"{ohne_quelle.abschalten(liste)} Artikel abgeschaltet (online entfernt, nicht aktiv gesetzt).")
