"""
Bilder und Produkttexte aus Icecat (Open Icecat, kostenlos) für Katalogartikel.

Gefragt wird über Hersteller + Herstellernummer, ersatzweise über die EAN. Die Antwort wird je Hersteller + Herstellernummer
in `Produktdaten` gemerkt; ein „nicht gefunden“ wird nach TAGE_NEU_FRAGEN erneut gefragt. Der Benutzername steht in der .env
(ICECAT_BENUTZER), ohne Eintrag gilt der öffentliche Zugang „openIcecat-live“ (nur Marken, die ihre Daten freigeben).
"""
import html
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import timedelta

from django.utils import timezone
from django.utils.html import escape, linebreaks

from .models import Produktdaten

API = "https://live.icecat.biz/api/"
BILDHOST = "images.icecat.biz"
TAGE_NEU_FRAGEN = 30
MAX_BILDER = 5
MAX_MERKMALE = 40
MAX_BILDGROESSE = 8 * 1024 * 1024
WARTEZEIT = 20


class IcecatFehler(Exception):
    """Icecat gerade nicht erreichbar: nichts merken, der nächste Lauf fragt erneut."""


def benutzer() -> str:
    return os.environ.get("ICECAT_BENUTZER", "").strip() or "openIcecat-live"


def schluessel(hersteller: str, herstellernummer: str) -> str:
    return f"{(hersteller or '').strip().casefold()}|{(herstellernummer or '').strip().casefold()}"[:260]


# -- HTTP (in Tests ersetzt) ---------------------------------------------------------------------------

class _NurIcecat(urllib.request.HTTPRedirectHandler):
    """Weiterleitungen nur zu Icecat über HTTPS, nie zu fremden oder internen Adressen."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        ziel = urllib.parse.urlsplit(newurl)
        if ziel.scheme != "https" or not (ziel.hostname or "").endswith("icecat.biz"):
            raise IcecatFehler(f"Weiterleitung zu fremder Adresse abgelehnt: {newurl[:80]}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_oeffner = urllib.request.build_opener(_NurIcecat)


def _abfrage(parameter: dict, wartezeit=WARTEZEIT):
    """JSON-Antwort von Icecat; None, wenn das Produkt dort nicht (frei) verfügbar ist."""
    adresse = API + "?" + urllib.parse.urlencode({"UserName": benutzer(), "Language": "de", **parameter})
    try:
        with _oeffner.open(urllib.request.Request(adresse, headers={"Accept": "application/json"}), timeout=wartezeit) as antwort:
            return json.loads(antwort.read())
    except urllib.error.HTTPError as fehler:
        if fehler.code in (400, 403, 404):  # unbekannt oder für den Zugang gesperrt (Markenbeschränkung)
            return None
        raise IcecatFehler(f"Icecat antwortet mit {fehler.code}")
    except (urllib.error.URLError, OSError, ValueError) as fehler:
        raise IcecatFehler(f"Icecat nicht erreichbar: {fehler}")


def bild_laden(adresse: str, wartezeit=WARTEZEIT) -> tuple:
    """(Endung, Inhalt) eines Icecat-Bildes. Nur von images.icecat.biz, nur JPG/PNG/WebP."""
    teile = urllib.parse.urlsplit(adresse)
    if teile.scheme != "https" or teile.hostname != BILDHOST:
        raise IcecatFehler(f"Bildadresse nicht von Icecat: {adresse[:80]}")
    endung = os.path.splitext(teile.path)[1].lstrip(".").lower().replace("jpeg", "jpg")
    if endung not in ("jpg", "png", "webp"):
        raise IcecatFehler(f"Bildtyp {endung or '?'} nicht unterstützt")
    try:
        with _oeffner.open(adresse, timeout=wartezeit) as antwort:
            inhalt = antwort.read(MAX_BILDGROESSE + 1)
    except (urllib.error.URLError, OSError, ValueError) as fehler:
        raise IcecatFehler(f"Bild nicht ladbar: {fehler}")
    if len(inhalt) > MAX_BILDGROESSE:
        raise IcecatFehler("Bild zu groß")
    return endung, inhalt


# -- Auswerten -----------------------------------------------------------------------------------------

def _text(wert) -> str:
    return wert.strip() if isinstance(wert, str) else ""


def _absatz(roh: str) -> str:
    """Icecat-HTML auf reinen Text zurückführen und neu als Absätze setzen: Fremdes HTML geht so nie ungeprüft in den Shop."""
    text = re.sub(r"(?i)<\s*br\s*/?>|</\s*p\s*>|</\s*li\s*>", "\n", roh)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    text = re.sub(r"\n\s*\n+", "\n\n", text).strip()
    return linebreaks(text, autoescape=True) if text else ""


def _merkmale(gruppen) -> str:
    zeilen = []
    for gruppe in gruppen or []:
        for m in gruppe.get("Features") or []:
            name = _text(((m.get("Feature") or {}).get("Name") or {}).get("Value"))
            wert = _text(m.get("PresentationValue"))
            if name and wert:
                zeilen.append(f"<tr><td>{escape(name)}</td><td>{escape(wert)}</td></tr>")
            if len(zeilen) >= MAX_MERKMALE:
                break
        if len(zeilen) >= MAX_MERKMALE:
            break
    return "<p><strong>Technische Daten</strong></p>\n<table>" + "".join(zeilen) + "</table>" if zeilen else ""


def auswerten(antwort: dict) -> dict:
    """Titel, Beschreibung (HTML, selbst erzeugt) und Bildadressen aus einer Icecat-Antwort."""
    daten = (antwort or {}).get("data") or {}
    info = daten.get("GeneralInfo") or {}
    lang = _text((info.get("Description") or {}).get("LongDesc"))
    zusammenfassung = _text((info.get("SummaryDescription") or {}).get("LongSummaryDescription"))
    beschreibung = "\n\n".join(t for t in (_absatz(lang or zusammenfassung), _merkmale(daten.get("FeaturesGroups"))) if t)
    bilder = []
    galerie = sorted(daten.get("Gallery") or [], key=lambda b: int(b.get("No") or 0) if str(b.get("No") or "").isdigit() else 0)
    for b in [daten.get("Image") or {}] + galerie:
        adresse = _text(b.get("HighPic") or b.get("Pic"))
        if adresse and adresse not in bilder:
            bilder.append(adresse)
    return {"titel": _text(info.get("Title"))[:255], "beschreibung": beschreibung, "bilder": bilder[:MAX_BILDER]}


def produktdaten(eintrag, wartezeit=WARTEZEIT) -> Produktdaten:
    """Gemerkte oder frisch abgefragte Daten zu einem Preislistenartikel."""
    key, ean = schluessel(eintrag.hersteller, eintrag.herstellernummer), eintrag.ean.strip()
    if not (eintrag.hersteller.strip() and eintrag.herstellernummer.strip()):
        if not ean:
            return Produktdaten(schluessel=key, meldung="ohne Hersteller, Herstellernummer und EAN nicht zu finden")  # nicht merken
        key = f"ean|{ean}"  # sonst teilten sich alle Artikel ohne Nummer eine Antwort
    gemerkt = Produktdaten.objects.filter(schluessel=key).first()
    if gemerkt and (gemerkt.gefunden or gemerkt.abgerufen_am > timezone.now() - timedelta(days=TAGE_NEU_FRAGEN)):
        return gemerkt
    antwort = None
    if eintrag.hersteller.strip() and eintrag.herstellernummer.strip():
        antwort = _abfrage({"Brand": eintrag.hersteller.strip(), "ProductCode": eintrag.herstellernummer.strip()}, wartezeit)
    if antwort is None and eintrag.ean.strip():
        antwort = _abfrage({"GTIN": eintrag.ean.strip()}, wartezeit)
    leer, meldung = {"titel": "", "beschreibung": "", "bilder": []}, "bei Icecat nicht (frei) verfügbar"
    try:
        werte = auswerten(antwort) if antwort else leer
    except (AttributeError, TypeError, ValueError):  # unerwarteter Aufbau der Antwort
        werte, meldung = leer, "Antwort von Icecat nicht lesbar"
    gefunden = bool(werte["bilder"] or werte["beschreibung"])
    obj, _ = Produktdaten.objects.update_or_create(schluessel=key, defaults={
        **werte, "gefunden": gefunden, "abgerufen_am": timezone.now(), "meldung": "" if gefunden else meldung})
    return obj
