from django.core.management.base import BaseCommand, CommandError

from apps.kern import artikel_loeschen as al


class Command(BaseCommand):
    help = ("Löscht Artikel spurlos (Mandantendaten, Bilder, Lieferanten, Kundenpreise, Shop-Zuordnung, Lagerbewegungen ohne Beleg). "
            "Artikel in Belegen, Bestellungen, Wareneingängen, Rücksendungen, RMA, Werkstatt, Abos oder Gruppen werden nicht gelöscht. "
            "Standard ist die Vorschau; gelöscht wird nur mit --ausfuehren --bestaetigung JA.")

    def add_arguments(self, parser):
        parser.add_argument("nummern", nargs="+", help="Artikelnummern, mit Leerzeichen oder Komma getrennt")
        parser.add_argument("--ausfuehren", action="store_true", help="Wirklich löschen (sonst nur Vorschau)")
        parser.add_argument("--bestaetigung", default="", help="JA")

    def handle(self, *args, **optionen):
        from apps.stammdaten.models import Artikel
        nummern = [n.strip() for teil in optionen["nummern"] for n in teil.split(",") if n.strip()]
        artikel = list(Artikel.objects.filter(nummer__in=nummern).order_by("nummer"))
        fehlen = sorted(set(nummern) - {a.nummer for a in artikel})
        if fehlen:
            raise CommandError(f"Nicht gefunden: {', '.join(fehlen)} – es wurde nichts geändert.")
        u = al.umfang(artikel)
        for zeile in al.zusammenfassung(artikel, u):
            self.stdout.write(zeile)
        if u["hindernisse"]:
            for text in u["hindernisse"]:
                self.stderr.write(f"Hindernis: {text}")
            raise CommandError("Nicht gelöscht, es wurde nichts geändert.")
        if not optionen["ausfuehren"]:
            self.stdout.write("VORSCHAU – es wurde nichts geändert. Zum Löschen: --ausfuehren --bestaetigung JA")
            return
        try:
            geloescht = al.ausfuehren(artikel, optionen["bestaetigung"])
        except ValueError as fehler:
            raise CommandError(str(fehler))
        self.stdout.write(self.style.SUCCESS(f"Gelöscht: {len(artikel)} Artikel, {sum(geloescht.values())} Zeilen insgesamt."))
