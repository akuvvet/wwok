from django.core.management.base import BaseCommand, CommandError

from apps.kern import kunde_loeschen as kl


class Command(BaseCommand):
    help = ("Löscht einen Kunden ganz, samt seinen Belegen, Zahlungen und Lagerbewegungen. Shop-Bestellungen bleiben als Merker ohne "
            "Beleg (sonst käme die Bestellung beim nächsten Abgleich wieder). Standard ist die Vorschau; gelöscht wird nur mit "
            "--ausfuehren --bestaetigung <Kundennummer>. Festgeschriebene Rechnungen/Gutschriften und Werkstatt, Abo, ESD, "
            "Mahnung, Kasse, Lastschrift, Bankumsatz verhindern das Löschen.")

    def add_arguments(self, parser):
        parser.add_argument("suche", help="Kundennummer oder Name (z. B. \"Hajo Voigt\")")
        parser.add_argument("--ausfuehren", action="store_true", help="Wirklich löschen (sonst nur Vorschau)")
        parser.add_argument("--bestaetigung", default="", help="Kundennummer zur Bestätigung")

    def handle(self, *args, **optionen):
        treffer = list(kl.kunden_finden(optionen["suche"])[:20])
        if not treffer:
            raise CommandError(f"Kein Kunde zu „{optionen['suche']}“ gefunden.")
        if len(treffer) > 1:
            for k in treffer:
                self.stdout.write(f"  {k.nummer}: {k.name1} {k.name2} {k.email}".rstrip())
            raise CommandError("Mehrere Kunden gefunden – bitte mit der Kundennummer aufrufen.")
        kunde = treffer[0]
        u = kl.umfang(kunde)
        for zeile in kl.zusammenfassung(kunde, u):
            self.stdout.write(zeile)
        if u["hindernisse"]:
            for text in u["hindernisse"]:
                self.stderr.write(f"Hindernis: {text}")
            raise CommandError("Nicht gelöscht, es wurde nichts geändert.")
        if not optionen["ausfuehren"]:
            self.stdout.write(f"VORSCHAU – es wurde nichts geändert. Zum Löschen: --ausfuehren --bestaetigung {kunde.nummer}")
            return
        try:
            geloescht = kl.ausfuehren(kunde, optionen["bestaetigung"])
        except ValueError as fehler:
            raise CommandError(str(fehler))
        self.stdout.write(self.style.SUCCESS(f"Gelöscht: {sum(geloescht.values())} Zeilen."))
