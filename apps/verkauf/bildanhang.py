"""
Produktbilder als Anhang der Angebotsmail (Wunsch des Nutzers 28.12.2026).

- Eigene Artikel: Haken „Bild beim Angebot mitsenden“ im Reiter Bilder (Artikel.bild_mitsenden); mitgesendet wird das Hauptbild.
- P-Artikel: am Angebot unter der Position. Das Bild kommt vom verknüpften eigenen Artikel oder von Icecat; findet sich keines,
  lädt man es von Hand hoch. Es wird je Produkt gemerkt (PreislistenBild) und gilt für alle Angebote;
  entfällt die Preislistenzeile, hält die Angebotsposition es fest (Position.preislistenbild).
- Beim Senden des Angebots gehen die Bilder ohne Rückfrage mit, einzeln wie im Sammelversand; Unterpositionen einer Gruppe zählen mit.
"""
import logging
import re
from io import BytesIO

from django.core.files.base import ContentFile
from django.db import transaction
from PIL import Image, ImageOps

from apps.stammdaten.models import PreislistenBild

from .models import Belegart

log = logging.getLogger(__name__)
KANTE = 1600  # längste Seite der verschickten Bilder in Pixel
MAX_MAIL_BYTES = 10 * 1024 * 1024  # PDF und Bilder in der Mail zusammen; größere Mails lehnen viele Anbieter ab
KODIERUNG = 1.37  # so viel größer werden Anhänge in der Mail (Base64 mit Zeilenumbrüchen)
ICECAT_WARTEZEIT = 8  # Sekunden je Abfrage, der Benutzer wartet darauf


class KeinBild(ValueError):
    """Kein brauchbares Bild; der Text geht als Meldung an den Benutzer."""


def verkleinern(daten: bytes) -> bytes:
    """Bild als JPG mit höchstens KANTE Pixeln, Transparenz auf Weiß."""
    try:
        with Image.open(BytesIO(daten)) as roh:
            bild = ImageOps.exif_transpose(roh)
            bild.thumbnail((KANTE, KANTE))
            rgba = bild.convert("RGBA")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as fehler:
        raise KeinBild("Das Bild ist nicht lesbar.") from fehler
    flach = Image.new("RGB", rgba.size, (255, 255, 255))
    flach.paste(rgba, mask=rgba.getchannel("A"))
    puffer = BytesIO()
    flach.save(puffer, "JPEG", quality=85)
    return puffer.getvalue()


def _lesen(feld) -> bytes:
    try:
        with feld.open("rb") as datei:
            return datei.read()
    except (OSError, ValueError) as fehler:
        raise KeinBild("Die Bilddatei fehlt.") from fehler


def hauptbild(artikel):
    return next(iter(sorted(artikel.bilder.all(), key=lambda b: (b.position, b.pk))), None) if artikel else None


# ---- P-Artikel ---------------------------------------------------------------------------------------

def suchen(eintrag) -> tuple:
    """(Bilddaten, Herkunft) zu einem Preislistenartikel; KeinBild, wenn weder der eigene Artikel noch Icecat eines hat."""
    from apps.shop import icecat
    eigenes = hauptbild(eintrag.artikel)
    if eigenes is not None:
        try:
            return verkleinern(_lesen(eigenes.bild)), PreislistenBild.Quelle.ARTIKEL
        except KeinBild:
            pass
    von_hand = "Bitte das Bild von Hand hochladen."
    try:
        adressen = icecat.produktdaten(eintrag, wartezeit=ICECAT_WARTEZEIT).bilder
        if adressen:
            return verkleinern(icecat.bild_laden(adressen[0], wartezeit=ICECAT_WARTEZEIT)[1]), PreislistenBild.Quelle.ICECAT
    except (icecat.IcecatFehler, KeinBild) as fehler:
        log.warning("Bild zu %s: %s", eintrag, fehler)
        raise KeinBild(f"{eintrag.bezeichnung}: Das Bild ließ sich gerade nicht von Icecat laden. {von_hand}") from fehler
    raise KeinBild(f"{eintrag.bezeichnung}: Kein Bild gefunden. {von_hand}")


def speichern(position, daten: bytes, quelle) -> PreislistenBild:
    """Bild (schon verkleinert) für das Produkt der Position merken und zum Mitsenden vormerken; ein altes wird ersetzt."""
    eintrag, bild = position.preisliste_artikel, bild_von(position)
    schluessel = PreislistenBild.schluessel_von(eintrag) if eintrag else PreislistenBild.pruefsumme(f"position|{position.pk}")
    with transaction.atomic():  # nie ein Datensatz ohne Bilddatei
        if bild is None:
            bild, _ = PreislistenBild.objects.get_or_create(  # gleichzeitig dasselbe Produkt: der zweite ersetzt das Bild des ersten
                schluessel=schluessel, defaults={"produkt": position.bezeichnung, "mitsenden": False})
        alt = bild.bild.name
        bild.quelle, bild.mitsenden = quelle, True
        bild.bild.save("bild.jpg", ContentFile(daten), save=False)
        bild.save()
        if eintrag is None and position.preislistenbild_id != bild.pk:
            type(position).objects.filter(pk=position.pk).update(preislistenbild=bild)  # nur der Bildbezug, der Beleg bleibt unberührt
            position.preislistenbild = bild
    if alt and alt != bild.bild.name:
        bild.bild.storage.delete(alt)
    return bild


# ---- Positionen und Mail ------------------------------------------------------------------------------

def _preislistenbilder(positionen) -> dict:
    """{Schlüssel: Bild} zu allen Preislistenzeilen der Positionen, in einer Abfrage."""
    schluessel = {PreislistenBild.schluessel_von(p.preisliste_artikel) for p in positionen if p.preisliste_artikel_id}
    return {b.schluessel: b for b in PreislistenBild.objects.filter(schluessel__in=schluessel)} if schluessel else {}


def bild_von(p, merken=None):
    """Gemerktes Bild der Position: über die Preislistenzeile, sonst das an der Position festgehaltene."""
    if p.preisliste_artikel_id:
        merken = _preislistenbilder([p]) if merken is None else merken
        return merken.get(PreislistenBild.schluessel_von(p.preisliste_artikel)) or p.preislistenbild
    return p.preislistenbild


def mit_bildbereich(p) -> bool:
    """Bekommt die Position den Bereich „Bild mitsenden“? P-Artikel immer (auch wenn die Preislistenzeile entfallen ist);
    aus P gewordene eigene Artikel nur, solange nicht der Haken im Artikelstamm gilt."""
    if p.artikel_id:
        return bool(p.preislistenbild_id) and not p.artikel.bild_mitsenden
    return p.typ == "P"


def bild_festhalten(positionen):
    """Vor dem Lösen der Preislistenzeile (Import ohne den Artikel, Umstellung auf einen eigenen Artikel): Angebotspositionen
    merken sich ihr Bild selbst, sonst ginge das Angebot danach ohne Bild und ohne Hinweis raus."""
    offen = list(positionen.filter(beleg__art=Belegart.ANGEBOT, preisliste_artikel__isnull=False).select_related("preisliste_artikel"))
    merken = _preislistenbilder(offen)
    for p in offen:
        bild = merken.get(PreislistenBild.schluessel_von(p.preisliste_artikel))
        if bild:
            type(p).objects.filter(pk=p.pk).update(preislistenbild=bild)


def _artikel_mit_haken(p):
    """Eigener Artikel der Position (bei Typ P der verknüpfte), dessen Bild laut Artikelstamm mitgesendet wird."""
    artikel = p.artikel if p.artikel_id else p.preisliste_artikel.artikel if p.preisliste_artikel_id else None
    return artikel if artikel is not None and artikel.bild_mitsenden else None


def anzeige(beleg, positionen):
    """Setzt an den Positionen eines Angebots p.bild_status („geht mit“ / „fehlt“ / leer), p.bildbereich und p.pl_bild."""
    if beleg.art != Belegart.ANGEBOT:
        return
    merken = _preislistenbilder(positionen)
    for p in positionen:
        p.bildbereich = mit_bildbereich(p)
        p.pl_bild = bild_von(p, merken) if p.bildbereich else None
        artikel = _artikel_mit_haken(p)
        if p.pl_bild is not None:
            p.bild_status = "geht mit" if p.pl_bild.mitsenden else ""
        else:
            p.bild_status = "" if artikel is None else "geht mit" if hauptbild(artikel) else "fehlt"


def _dateiname(bezeichnung: str, vergeben: set) -> str:
    basis = re.sub(r"\s+", " ", re.sub(r"[^\w\-. ]+", " ", bezeichnung)).strip(" .")[:60].strip(" .") or "Bild"
    name, nr = f"{basis}.jpg", 1
    while name.casefold() in vergeben:
        nr += 1
        name = f"{basis} {nr}.jpg"
    vergeben.add(name.casefold())
    return name


def quellen(beleg) -> tuple:
    """([(Bezeichnung, Bilddatei)], [Hinweise]) – jedes Produkt einmal, in der Reihenfolge der Positionen; nur beim Angebot."""
    if beleg.art != Belegart.ANGEBOT:
        return [], []
    positionen = list(beleg.positionen.select_related("artikel", "preisliste_artikel__artikel", "preislistenbild")
                      .prefetch_related("artikel__bilder", "preisliste_artikel__artikel__bilder"))
    merken, gesehen, dateien, hinweise = _preislistenbilder(positionen), set(), [], []
    for p in positionen:
        eigenes = bild_von(p, merken) if mit_bildbereich(p) else None
        if eigenes is not None:
            kennung, feld = ("p", eigenes.pk), eigenes.bild if eigenes.mitsenden else None
        else:
            artikel = _artikel_mit_haken(p)
            if artikel is None:
                continue
            bild = hauptbild(artikel)
            kennung, feld = ("a", artikel.pk), bild.bild if bild else None
            if feld is None and kennung not in gesehen:
                hinweise.append(f"{p.bezeichnung}: kein Bild hinterlegt, ohne Bild gesendet.")
        if kennung in gesehen:
            continue
        gesehen.add(kennung)
        if feld:
            dateien.append((p.bezeichnung, feld))
    return dateien, hinweise


def anhaenge(beleg, belegt: int = 0) -> tuple:
    """([(Dateiname, Bytes)], [Hinweise]) für die Mail; belegt = Größe des PDF. Was fehlt oder nicht mehr in die Mail passt,
    bleibt weg und steht in den Hinweisen – das Angebot selbst geht immer raus."""
    dateien, hinweise = quellen(beleg)
    fertig, vergeben = [], set()
    for bezeichnung, feld in dateien:
        try:
            daten = verkleinern(_lesen(feld))
        except KeinBild as fehler:
            hinweise.append(f"{bezeichnung}: {fehler} Ohne dieses Bild gesendet.")
            continue
        if (belegt + len(daten)) * KODIERUNG > MAX_MAIL_BYTES:
            hinweise.append(f"{bezeichnung}: Bild nicht mitgesendet, die Mail wäre größer als {MAX_MAIL_BYTES // (1024 * 1024)} MB.")
            continue
        belegt += len(daten)
        fertig.append((_dateiname(bezeichnung, vergeben), daten))
    return fertig, hinweise
