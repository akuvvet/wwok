"""Zeitlimit für Sammelaktionen: gunicorn bricht eine Anfrage nach 30 s ab (deploy/PLESK.md). Deshalb beginnt nach Ablauf der
Frist keine weitere Mail; der Rest wird gemeldet und folgt mit der nächsten Anfrage."""
import time

MAIL_ZEITLIMIT = 20  # Sekunden: Sammelversand mit Klick je Lauf, danach „bitte erneut senden“
ABSCHNITT = 15  # Sekunden je Teil eines Laufs, der sich über die Ergebnisseite selbst fortsetzt (wie die Versandliste)
OFFEN_TEXT = "Noch offen – bitte erneut senden."


class Zeitlimit:
    def __init__(self, sekunden=None):
        self.ende = time.monotonic() + (MAIL_ZEITLIMIT if sekunden is None else sekunden)

    def abgelaufen(self) -> bool:
        return time.monotonic() >= self.ende
