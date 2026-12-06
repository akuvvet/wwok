from django.core.management.base import BaseCommand

from apps.einkauf import ohne_quelle


class Command(BaseCommand):
    help = ("Zeigt Online-Artikel (Typ A), die kein Lieferant in seiner Preisliste führt (weder verknüpft noch mit derselben "
            "Herstellernummer), ohne eigenen Bestand und ohne Haken „ohne Lieferantenupdate“, dazu Online-Gruppenartikel mit einer "
            "solchen oder einer nicht aktiven Komponente. Mit --ausfuehren werden die Artikel offline und nicht aktiv, die "
            "Gruppenartikel offline gesetzt; der Shopabgleich setzt sie dann im Shop inaktiv.")

    def add_arguments(self, parser):
        parser.add_argument("--ausfuehren", action="store_true", help="wirklich abschalten (ohne: nur Vorschau)")

    def handle(self, ausfuehren=False, **opts):
        ok, grund = ohne_quelle.preislisten_aktuell()
        if not ok:
            self.stdout.write(f"ACHTUNG: {grund} – das Ergebnis kann zu viele Artikel enthalten.")
        liste = ohne_quelle.kandidaten()
        gruppen = ohne_quelle.gruppen_kandidaten(liste)
        for a in liste:
            self.stdout.write(f"{a.nummer:>10}  HNR {a.herstellernummer or '–':30}  {a.bezeichnung[:70]}")
        for g, komponenten in gruppen:
            self.stdout.write(f"{g.nummer:>10}  GRUPPE wegen {', '.join(k.nummer for k in komponenten):23}  {g.bezeichnung[:70]}")
        if not ausfuehren:
            self.stdout.write(f"{len(liste)} Artikel und {len(gruppen)} Gruppenartikel würden abgeschaltet (Vorschau). Ausnahmen mit "
                              "Haken „ohne Lieferantenupdate“ in der Artikelmaske; abschalten mit --ausfuehren.")
            return
        ohne_quelle.abschalten(liste + [g for g, _ in gruppen])
        self.stdout.write(f"{len(liste)} Artikel abgeschaltet (online entfernt, nicht aktiv gesetzt), "
                          f"{len(gruppen)} Gruppenartikel offline gesetzt.")
