from django.core.management.base import BaseCommand, CommandError

from apps.verkauf.models import Beleg, Belegart
from apps.verkauf.zugferd import archiv_erneuern, archiv_holen, beleg_pdf_mit_xml


class Command(BaseCommand):
    help = ("Erzeugt das archivierte PDF einer Rechnung/Gutschrift neu, z. B. nach einer Korrektur der Darstellung "
            "(Lizenzschlüssel je Zeile, 02.12.2026). Inhalt und Beträge bleiben gleich; die bisherige Fassung bleibt als frühere "
            "Fassung unveränderlich erhalten (GoBD). Standard ist die Vorschau; erneuert wird nur mit --ausfuehren.")

    def add_arguments(self, parser):
        parser.add_argument("nummer", help="Belegnummer, z. B. RE2026-519096")
        parser.add_argument("--mandant", help="Kurzname, falls die Nummer in beiden Mandanten vorkommt")
        parser.add_argument("--grund", default="", help="Grund (Pflicht beim Ausführen)")
        parser.add_argument("--ausfuehren", action="store_true")

    def handle(self, *args, **o):
        qs = Beleg.objects.filter(nummer=o["nummer"], art__in=(Belegart.RECHNUNG, Belegart.GUTSCHRIFT))
        if o["mandant"]:
            qs = qs.filter(mandant__kurzname__iexact=o["mandant"])
        belege = list(qs.select_related("mandant", "kunde")[:3])
        if not belege:
            raise CommandError(f"Rechnung/Gutschrift {o['nummer']} nicht gefunden.")
        if len(belege) > 1:
            raise CommandError("Die Nummer gibt es in mehreren Mandanten – bitte --mandant angeben.")
        b = belege[0]
        if not b.abgeschlossen:
            raise CommandError(f"{b} ist nicht abgeschlossen – das PDF wird ohnehin jedes Mal neu erzeugt.")
        archiv = archiv_holen(b)
        self.stdout.write(f"{b} [{b.mandant}] {b.kunde.name1}, {b.summe_brutto} € brutto")
        self.stdout.write(f"Archiviert seit {archiv.erstellt_am:%d.%m.%Y %H:%M}" if archiv else "Noch nicht archiviert (wird beim nächsten Abruf erzeugt).")
        if not o["ausfuehren"]:
            self.stdout.write("VORSCHAU – nichts geändert. Zum Erneuern: --ausfuehren --grund \"…\"")
            return
        grund = o["grund"].strip()
        if not grund:
            raise CommandError("Bitte --grund angeben.")
        alt = archiv_erneuern(b, grund=grund)
        beleg_pdf_mit_xml(b)
        neu = archiv_holen(b)
        self.stdout.write(self.style.SUCCESS(
            f"PDF neu erzeugt{' und archiviert' if neu else ''}" + (", frühere Fassung aufbewahrt." if alt else ".")))
