"""Bankumsätze, die beim falschen Mandanten eingelesen wurden, zum richtigen umziehen.

    python manage.py bankumsatz_umziehen --von OKAY --nach ZONE --ab 2026-12-08            (zählt nur)
    python manage.py bankumsatz_umziehen --von OKAY --nach ZONE --ab 2026-12-08 --ausfuehren

Voraussetzung: die Bankkonten von „nach“ sind mit IBAN eingetragen (Verwaltung → Mandanten → Konten).
"""
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from apps.finanzen import bank
from apps.kern.models import Mandant


class Command(BaseCommand):
    help = "Zieht falsch eingelesene Bankumsätze zum richtigen Mandanten um (ohne --ausfuehren wird nur gezählt)."

    def add_arguments(self, parser):
        parser.add_argument("--von", required=True, help="Kurzname des Mandanten, bei dem die Umsätze fälschlich stehen")
        parser.add_argument("--nach", required=True, help="Kurzname des Mandanten, dem das Bankkonto gehört")
        parser.add_argument("--ab", type=date.fromisoformat, help="nur Umsätze, die ab diesem Tag eingelesen wurden (JJJJ-MM-TT)")
        parser.add_argument("--ausfuehren", action="store_true", help="wirklich umziehen")

    def handle(self, *args, **optionen):
        try:
            von = Mandant.objects.get(kurzname__iexact=optionen["von"])
            nach = Mandant.objects.get(kurzname__iexact=optionen["nach"])
        except Mandant.DoesNotExist:
            raise CommandError("Mandant nicht gefunden.")
        if von == nach:
            raise CommandError("--von und --nach sind derselbe Mandant.")
        if not bank.eigene_ibans(nach) - bank.eigene_ibans(von):
            raise CommandError(f"Bei {nach.kurzname} ist kein eigenes Bankkonto mit IBAN eingetragen (Verwaltung → Mandanten → Konten).")
        e = bank.umziehen(von, nach, optionen["ab"], optionen["ausfuehren"])
        self.stdout.write(f"{e['gefunden']} Umsätze bei {von.kurzname} gehören zu einem Konto von {nach.kurzname}.")
        self.stdout.write(f"  {e['umgezogen']} ziehen um, {e['schon_da']} gibt es bei {nach.kurzname} schon (werden bei {von.kurzname} "
                          f"entfernt), {e['bleiben']} sind zugeordnet und bleiben (von Hand prüfen).")
        if optionen["ausfuehren"]:
            self.stdout.write(self.style.SUCCESS(f"Erledigt. {e['automatisch']} davon bei {nach.kurzname} automatisch zugeordnet."))
        else:
            self.stdout.write("Nur gezählt, nichts geändert. Zum Umziehen: --ausfuehren anhängen.")
