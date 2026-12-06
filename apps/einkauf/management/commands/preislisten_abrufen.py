from django.core.management.base import BaseCommand

from apps.einkauf import bestpreis, ohne_quelle, preislisten
from apps.einkauf.models import Preislistenprofil


class Command(BaseCommand):
    help = ("Ruft die Preislisten ab (FTP, SFTP, URL), deren Intervall abgelaufen ist, und importiert sie. "
            "Gedacht für einen stündlichen Cron-Aufruf; mit --alle werden alle aktiven Profile sofort abgerufen. "
            "Danach wird – falls im Zeitplan eingestellt – der günstigste EK in die Artikel übernommen.")

    def add_arguments(self, parser):
        parser.add_argument("--alle", action="store_true", help="Intervall ignorieren")
        parser.add_argument("--profil", type=int, action="append", help="nur dieses Profil (ID) sofort abrufen; mehrfach möglich")

    def handle(self, alle=False, profil=None, **opts):
        if profil:  # Knopf „Jetzt abrufen“ je Preisliste
            profile = list(Preislistenprofil.objects.filter(aktiv=True, pk__in=profil).exclude(quelle="upload"))
        elif alle:
            profile = list(Preislistenprofil.objects.filter(aktiv=True).exclude(quelle="upload"))
        else:
            profile = list(preislisten.faellige_profile())
        importiert = False
        for profil in profile:
            try:
                dateiname, inhalt = preislisten.abrufen(profil)
                protokoll = preislisten.importieren(profil, inhalt, dateiname)
                importiert = True
                self.stdout.write(f"{profil}: {protokoll.meldung}")
            except Exception as fehler:  # ein fehlerhaftes Profil darf die übrigen und den Bestpreis-Lauf nicht aufhalten
                self.stderr.write(f"{profil}: {fehler}")
        if not profile:
            self.stdout.write("Keine Preisliste fällig.")
        meldung = bestpreis.geplanter_lauf(preislisten_importiert=importiert)
        if meldung:
            self.stdout.write(f"Günstigster EK übernommen: {meldung}")
        if importiert:  # Online-Artikel, die kein Lieferant mehr führt, aus dem Shop nehmen (Entscheidung 06.12.2026)
            try:
                meldung = ohne_quelle.automatisch()
            except Exception as fehler:
                meldung = f"Artikel ohne Lieferant: Fehler {fehler}"
            if meldung:
                self.stdout.write(meldung)
