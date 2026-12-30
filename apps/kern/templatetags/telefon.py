"""Rufnummern per Mausklick wählen: {{ kunde.telefon|anrufen }} bzw. {{ a.telefon|anrufen:a.durchwahl }}.

Der Link (tel:) wird vom Telefonprogramm des Arbeitsplatzes gewählt, das an der FRITZ!Box als IP-Telefon angemeldet ist.
WaWOK selbst spricht nicht mit der FRITZ!Box: der Server steht außerhalb des Firmennetzes und braucht keine Zugangsdaten.
"""
import re

from django import template
from django.utils.html import format_html

register = template.Library()

NUMMER = re.compile(r"\+?[\d\s\-–/().]+")
MIN_ZIFFERN = 3
MAX_ZIFFERN = 17  # 15 Ziffern international plus „00“; mehr heißt: zwei Nummern im Feld


def waehlnummer(telefon, durchwahl="") -> str:
    """Nur Ziffern, so wie man sie in Deutschland wählt: „+49 (0)221 / 12-34“ → „02211234“, „+43 1 …“ → „00431…“.
    Leer, wenn der Text keine eindeutige Rufnummer ist (z. B. zwei Nummern oder ein Name dahinter)."""
    text = str(telefon or "").strip()
    if not NUMMER.fullmatch(text):
        return ""
    if text.startswith(("+", "00")):
        text = re.sub(r"\(\s*0\s*\)", "", text)  # „+49 (0)221“: die 0 wird mit Landesvorwahl nicht gewählt
    ziffern = re.sub(r"\D", "", text)
    if text.startswith("+"):
        ziffern = "00" + ziffern
    if ziffern.startswith("0049"):
        ziffern = "0" + ziffern[4:].lstrip("0")
    ziffern += re.sub(r"\D", "", str(durchwahl or ""))
    return ziffern if MIN_ZIFFERN <= len(ziffern) <= MAX_ZIFFERN else ""


@register.filter
def anrufen(telefon, durchwahl=""):
    """Rufnummer als Link zum Anwählen; ohne eindeutige Nummer nur der Text, leer bleibt leer."""
    if not telefon:
        return ""
    anzeige = f"{telefon}-{durchwahl}" if durchwahl else str(telefon)
    nummer = waehlnummer(telefon, durchwahl)
    if not nummer:
        return anzeige
    return format_html('<a href="tel:{}" title="Anrufen: {}">{}</a>', nummer, nummer, anzeige)
