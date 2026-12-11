"""Automatischer Bankauszug-Upload: ein Skript auf dem Büro-PC schickt die Exportdatei der Banksoftware (z. B. StarMoney).

Ohne Anmeldung, dafür mit eigenem Schlüssel je Mandant aus der .env (BANK_UPLOAD_SCHLUESSEL_<KURZNAME>). Ohne Schlüssel in
der .env ist die Schnittstelle für diesen Mandanten aus. Die Datei kommt als Rohinhalt der Anfrage, eingelesen wird sie mit
demselben Import wie beim Hochladen von Hand (Dubletten werden übersprungen). Übernommen werden nur Umsätze der letzten
TAGE_ZURUECK Tage (Entscheidung des Nutzers 08.12.2026: StarMoney exportiert für ein neues Konto den ganzen Verlauf seit 2008);
ältere zählt die Antwort als „zu_alt“. Der Upload von Hand übernimmt weiter alles. Nennt die Datei ihr Bankkonto und ist es
beim Mandanten nicht eingetragen, wird sie mit 409 abgelehnt (auch von Hand: Fehlermeldung).
"""
from datetime import timedelta
import hmac
import logging
import os

from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from apps.kern.models import Mandant

from . import bank

protokoll = logging.getLogger("wwok.bankupload")

SCHLUESSEL_MIN = 32  # kürzere Schlüssel gelten als nicht gesetzt
GROESSE_MAX = 20 * 1024 * 1024  # ganzer Verlauf eines Kontos seit 2008: rund 6,5 MB (08.12.2026)
TAGE_ZURUECK = 90


def heute():
    return timezone.localdate()


def schluessel(mandant) -> str:
    wert = os.environ.get(f"BANK_UPLOAD_SCHLUESSEL_{mandant.kurzname.upper()}", "")
    return wert if len(wert) >= SCHLUESSEL_MIN else ""


def eingerichtet(mandant) -> bool:
    return bool(schluessel(mandant))


def _erlaubt(request, mandant) -> bool:
    kopf = request.headers.get("Authorization", "")
    soll = schluessel(mandant) if mandant else ""
    if not soll or not kopf.startswith("Bearer "):
        return False
    return hmac.compare_digest(kopf[7:].strip().encode(), soll.encode())


@csrf_exempt
@require_POST
def upload(request, kurzname):
    mandant = Mandant.objects.filter(kurzname__iexact=kurzname, aktiv=True).first()
    if not _erlaubt(request, mandant):
        # dieselbe Antwort für unbekannten Mandanten, fehlenden und falschen Schlüssel: nichts verraten
        # %r: der Kurzname kommt ungeprüft aus der Adresse (keine gefälschten Protokollzeilen); die IP steht im nginx-Protokoll
        protokoll.warning("Bank-Upload abgelehnt: Mandant %r", kurzname[:30])
        return JsonResponse({"fehler": "Zugriff verweigert."}, status=403)
    try:
        laenge = int(request.headers.get("Content-Length") or 0)
    except ValueError:
        laenge = 0
    if laenge > GROESSE_MAX:
        return JsonResponse({"fehler": f"Datei zu groß (höchstens {GROESSE_MAX // (1024 * 1024)} MB)."}, status=413)
    # read() statt body: body ist auf DATA_UPLOAD_MAX_MEMORY_SIZE (2,5 MB) begrenzt; die Grenze hier ist GROESSE_MAX
    inhalt = request.read(GROESSE_MAX + 1)
    if len(inhalt) > GROESSE_MAX:
        return JsonResponse({"fehler": f"Datei zu groß (höchstens {GROESSE_MAX // (1024 * 1024)} MB)."}, status=413)
    if not inhalt.strip():
        return JsonResponse({"fehler": "Die Datei ist leer."}, status=422)
    name = "auszug.xml" if inhalt.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(b"<") else "auszug.csv"
    try:
        ergebnis = bank.importiere(mandant, name, inhalt, ab=heute() - timedelta(days=TAGE_ZURUECK))
    except bank.FremdesKonto as fehler:
        # 409: die Datei ist in Ordnung, gehört aber nicht hierher – das PC-Skript lässt sie für den anderen Mandanten liegen
        protokoll.warning("Bank-Upload %s abgelehnt: %s", mandant.kurzname, fehler)
        return JsonResponse({"fehler": str(fehler)}, status=409)
    except bank.ImportFehler as fehler:
        protokoll.warning("Bank-Upload %s nicht lesbar: %s", mandant.kurzname, fehler)
        return JsonResponse({"fehler": str(fehler)}, status=422)
    protokoll.info("Bank-Upload %s: %s gelesen, %s neu, %s doppelt, %s automatisch zugeordnet", mandant.kurzname,
                   ergebnis["gelesen"], ergebnis["neu"], ergebnis["doppelt"], ergebnis["automatisch"])
    return JsonResponse(ergebnis)
