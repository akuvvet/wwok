from decimal import Decimal
from io import BytesIO

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from PIL import Image, ImageOps

from apps.lager.models import Bewegungsart, Lagerbewegung
from apps.verkauf.mail import MailFehler, ausfuellen, senden_an
from apps.verkauf.models import Beleg, Belegart, Mailart, Nummernkreis, Position

from .models import STATUS_MIT_MAIL, Freigabe, Reparatur, ReparaturFoto, ReparaturPosition, Status

MAILART = {
    Status.ANGENOMMEN: Mailart.REPARATUR_ANGENOMMEN,
    Status.IN_REPARATUR: Mailart.REPARATUR_LAEUFT,
    Status.FERTIG: Mailart.REPARATUR_FERTIG,
}


@transaction.atomic
def annehmen(mandant, kunde, geraet, fehler, seriennummer="", zubehoer="", artikel=None, garantie=False, benutzer=None) -> Reparatur:
    nummer = Nummernkreis.naechste(mandant, "WS", timezone.localdate().year)
    return Reparatur.objects.create(
        mandant=mandant, nummer=nummer, kunde=kunde, geraet=geraet, fehler=fehler, seriennummer=seriennummer,
        zubehoer=zubehoer, artikel=artikel, garantie=garantie, angenommen_von=benutzer)


def statuslink(reparatur, absolut=None) -> str:
    """Adresse der öffentlichen Statusseite. „absolut“ ist request.build_absolute_uri; ohne Anfrage (Aufruf aus einem
    Befehl) gilt die erste echte Adresse aus ALLOWED_HOSTS."""
    pfad = reverse("werkstatt:kundenstatus", args=[reparatur.status_token])
    if absolut:
        return absolut(pfad)
    host = next((h for h in settings.ALLOWED_HOSTS if h not in ("localhost", "127.0.0.1", "*") and not h.startswith(".")), "")
    return f"https://{host}{pfad}" if host else f"http://localhost:8000{pfad}"


def statusmail(reparatur, benutzer=None, absolut=None):
    """Statusmail an den Kunden; gibt eine Meldung zurück (oder None, wenn keine Mail nötig/möglich war)."""
    art = MAILART.get(reparatur.status)
    kunde = reparatur.kunde
    if art is None or not kunde.email:
        return None
    from apps.verkauf.mail import anrede_text
    m = reparatur.mandant
    betreff, text = ausfuellen(m, art, {
        "anrede": anrede_text(kunde), "geraet": reparatur.geraet, "nummer": reparatur.nummer,
        "status": reparatur.get_status_display(), "firma": m.firmenname, "kunde": kunde.name1,
        "statuslink": statuslink(reparatur, absolut)})
    try:
        senden_an(m, kunde.email, betreff, text, bezug=reparatur.nummer, benutzer=benutzer)
        return f"Statusmail an {kunde.email} gesendet."
    except MailFehler as fehler:
        return f"Statusmail nicht gesendet: {fehler}"


class OhneBerechnungRueckfrage(ValueError):
    """Abholen ohne Rechnung (und ohne Garantiefall) braucht eine ausdrückliche Bestätigung."""


@transaction.atomic
def status_setzen(reparatur, status, benutzer=None, mail=True, ohne_berechnung=False, absolut=None) -> str:
    """Setzt den Status. „abgeholt“ nur mit Rechnung oder bei Garantiefall; sonst Rückfrage (OhneBerechnungRueckfrage),
    erst mit ohne_berechnung=True wird gesetzt und der Verzicht am Auftrag vermerkt."""
    if status not in Status.values:
        raise ValueError("Unbekannter Status.")
    if status == Status.ABGEHOLT and not reparatur.rechnung_id and not reparatur.garantie:
        if not ohne_berechnung:
            raise OhneBerechnungRueckfrage("Ohne Berechnung abholen? Zu diesem Auftrag gibt es keine Rechnung und er ist kein Garantiefall.")
        wer = f" von {benutzer}" if benutzer else ""
        vermerk = f"{timezone.localdate():%d.%m.%Y}: Ohne Berechnung abgeholt (bestätigt{wer})."
        reparatur.interne_notiz = (reparatur.interne_notiz + chr(10) + vermerk).strip()
    reparatur.status = status
    heute = timezone.localdate()
    if status == Status.FERTIG:
        reparatur.fertig_am = heute
    elif status == Status.ABGEHOLT:
        reparatur.abgeholt_am = heute
        reparatur.fertig_am = reparatur.fertig_am or heute
    reparatur.save()
    return statusmail(reparatur, benutzer, absolut) if mail and status in STATUS_MIT_MAIL else None


@transaction.atomic
def kostenvoranschlag_speichern(reparatur, betrag, datum=None, freigabe="", freigabe_am=None, notiz="") -> Reparatur:
    """Kostenvoranschlag eintragen oder (alles leer) entfernen. Die Freigabe trägt die Werkstatt selbst ein."""
    notiz = (notiz or "").strip()[:200]
    heute = timezone.localdate()
    if betrag is None:
        if datum or freigabe_am or notiz or freigabe not in ("", Freigabe.OFFEN):
            raise ValueError("Bitte den Betrag des Kostenvoranschlags eintragen.")
        datum, freigabe, freigabe_am = None, "", None
    else:
        if not 0 < betrag < Decimal("10000000000"):
            raise ValueError("Der Betrag des Kostenvoranschlags muss größer als 0 sein.")
        betrag = betrag.quantize(Decimal("0.01"))
        datum = datum or heute
        freigabe = freigabe or Freigabe.OFFEN
        if freigabe not in Freigabe.values:
            raise ValueError("Unbekannte Freigabe.")
        freigabe_am = None if freigabe == Freigabe.OFFEN else (freigabe_am or heute)
        if datum > heute or (freigabe_am and freigabe_am > heute):
            raise ValueError("Das Datum darf nicht in der Zukunft liegen.")
        if freigabe_am and freigabe_am < datum:
            raise ValueError("Die Freigabe kann nicht vor dem Kostenvoranschlag liegen.")
    reparatur.kv_betrag, reparatur.kv_datum, reparatur.kv_notiz = betrag, datum, notiz
    reparatur.kv_freigabe, reparatur.kv_freigabe_am = freigabe, freigabe_am
    reparatur.save(update_fields=["kv_betrag", "kv_datum", "kv_freigabe", "kv_freigabe_am", "kv_notiz", "geaendert_am"])
    return reparatur


MAX_FOTO_BYTES = 8 * 1024 * 1024
FOTO_KANTE = 1600  # längste Kante des gespeicherten Fotos in Pixel
FOTO_VORSCHAU_KANTE = 320
FOTO_FORMATE = {"JPEG", "MPO", "PNG", "WEBP", "GIF"}  # MPO: JPG mancher Handykameras
MAX_FOTO_PIXEL = 50_000_000  # mehr braucht beim Entpacken zu viel Speicher und Zeit
MAX_FOTOS = 10  # je Anfrage


def _als_jpg(bild, kante) -> bytes:
    klein = bild.copy()
    klein.thumbnail((kante, kante))
    puffer = BytesIO()
    klein.save(puffer, "JPEG", quality=85)  # ohne EXIF: Aufnahmeort und Kameradaten werden nicht gespeichert
    return puffer.getvalue()


def _foto_lesen(datei):
    """Geprüftes, aufrecht gedrehtes RGB-Bild; ValueError, wenn die Datei zu groß oder kein Bild ist."""
    name = datei.name
    if datei.size > MAX_FOTO_BYTES:
        raise ValueError(f"{name}: Das Foto ist größer als {MAX_FOTO_BYTES // (1024 * 1024)} MB.")
    zu_viele = f"{name}: Das Foto hat mehr als {MAX_FOTO_PIXEL // 1_000_000} Megapixel – bitte mit kleinerer Auflösung aufnehmen."
    try:  # Image.open liest nur den Kopf: die Größe steht fest, bevor etwas entpackt wird
        datei.seek(0)
        with Image.open(datei) as roh:
            pixel = roh.width * roh.height
    except Image.DecompressionBombError:
        raise ValueError(zu_viele)
    except (OSError, ValueError, SyntaxError):
        pixel = 0  # unten als „kein lesbares Bild“ gemeldet
    if pixel > MAX_FOTO_PIXEL:
        raise ValueError(zu_viele)
    try:
        datei.seek(0)
        with Image.open(datei) as roh:
            if roh.format not in FOTO_FORMATE:
                raise ValueError("Format")
            roh.draft("RGB", (FOTO_KANTE, FOTO_KANTE))
            bild = ImageOps.exif_transpose(roh)
            if bild.mode in ("RGBA", "LA", "P"):  # Transparenz auf Weiß
                bild = bild.convert("RGBA")
                grund = Image.new("RGB", bild.size, (255, 255, 255))
                grund.paste(bild, mask=bild.getchannel("A"))
                return grund
            return bild.convert("RGB")
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise ValueError(f"{name}: kein lesbares Bild (JPG, PNG, WEBP oder GIF).")


def foto_speichern(reparatur, datei, benutzer=None) -> ReparaturFoto:
    """Prüft das Foto, verkleinert es auf höchstens FOTO_KANTE Pixel und legt es samt Vorschaubild ab."""
    if not reparatur.offen:
        raise ValueError("Der Auftrag ist abgeschlossen; Fotos lassen sich nicht mehr ändern.")
    bild = _foto_lesen(datei)
    foto = ReparaturFoto(reparatur=reparatur, hochgeladen_von=benutzer)
    foto.bild.save("foto.jpg", ContentFile(_als_jpg(bild, FOTO_KANTE)), save=False)
    foto.vorschau.save("vorschau.jpg", ContentFile(_als_jpg(bild, FOTO_VORSCHAU_KANTE)), save=False)
    foto.save()
    return foto


def fotos_speichern(reparatur, dateien, benutzer=None) -> tuple:
    """(Anzahl gespeichert, Fehlermeldungen): ein unbrauchbares Foto hält die übrigen nicht auf."""
    anzahl, fehler = 0, []
    if len(dateien) > MAX_FOTOS:
        fehler.append(f"Höchstens {MAX_FOTOS} Fotos auf einmal: {len(dateien) - MAX_FOTOS} Foto(s) wurden nicht gespeichert – "
                      "bitte danach erneut hochladen.")
    for datei in dateien[:MAX_FOTOS]:
        try:
            foto_speichern(reparatur, datei, benutzer)
            anzahl += 1
        except ValueError as meldung:
            fehler.append(str(meldung))
    return anzahl, fehler


def foto_loeschen(foto) -> None:
    if not foto.reparatur.offen:
        raise ValueError("Der Auftrag ist abgeschlossen; Fotos lassen sich nicht mehr ändern.")
    foto.delete()


def position_hinzufuegen(reparatur, art, bezeichnung, menge, preis, artikel=None) -> ReparaturPosition:
    if reparatur.rechnung_id or reparatur.teile_gebucht:  # sonst würde das Teil nie abgebucht bzw. nie berechnet
        raise ValueError("Es gibt bereits eine Rechnung bzw. gebuchte Teile; Positionen sind gesperrt.")
    if menge is None or menge <= 0:  # negative Menge wäre beim Abbuchen ein Lagerzugang ohne Ware
        raise ValueError("Die Menge muss größer als 0 sein.")
    steuer = artikel.steuersatz.prozent if artikel else Decimal("19")
    return ReparaturPosition.objects.create(reparatur=reparatur, art=art, artikel=artikel, bezeichnung=bezeichnung,
                                            menge=menge, einzelpreis=preis, steuer_prozent=steuer)


def werkstatt_bezugnahme(reparatur) -> str:
    """Bezugnahme der Werkstatt-Rechnung: wie bei der letzten Werkstatt-Rechnung des Kunden, sonst die Vorgabe „Werkstatt“."""
    from apps.verkauf.models import Bezugnahmetext
    letzte = (Reparatur.objects.filter(kunde=reparatur.kunde, mandant=reparatur.mandant, rechnung__isnull=False)
              .exclude(rechnung__bezugnahme="").order_by("-rechnung__belegdatum", "-rechnung_id")
              .values_list("rechnung__bezugnahme", flat=True).first())
    return letzte or Bezugnahmetext.vorgabe("werkstatt")


@transaction.atomic
def rechnung_erzeugen(reparatur, benutzer=None) -> Beleg:
    """Rechnung (nicht abgeschlossen) aus Teilen und Arbeitszeit; Teile werden erst beim Abschluss der Rechnung abgebucht."""
    if reparatur.garantie:
        raise ValueError("Garantiefälle werden nicht berechnet.")
    if reparatur.rechnung_id:
        raise ValueError("Es gibt schon eine Rechnung zu diesem Auftrag.")
    if not reparatur.positionen.exists():
        raise ValueError("Keine Positionen erfasst.")
    k = reparatur.kunde
    beleg = Beleg.objects.create(
        mandant=reparatur.mandant, art=Belegart.RECHNUNG, kunde=k, zahlungsbedingung=k.zahlungsbedingung,
        bezugnahme=werkstatt_bezugnahme(reparatur),
        bemerkung=f"Reparatur {reparatur.nummer}: {reparatur.geraet}" + (f" (SN {reparatur.seriennummer})" if reparatur.seriennummer else ""),
        rechnungsanschrift="\n".join(t for t in (k.name1, k.name2, k.strasse, f"{k.plz} {k.ort}") if t))
    for p in reparatur.positionen.all():
        Position.objects.create(
            beleg=beleg, typ=p.artikel.typ if p.artikel_id else "L", artikel=p.artikel, bezeichnung=p.bezeichnung,
            menge=p.menge, einzelpreis=p.einzelpreis, steuer_prozent=p.steuer_prozent)
    beleg.berechne()
    reparatur.rechnung = beleg
    reparatur.save()
    return beleg


@transaction.atomic
def garantieteile_buchen(reparatur, benutzer=None) -> int:
    """Garantiefall: verbaute Lagerteile als Werkstattverbrauch vom Bestand abbuchen (einmalig)."""
    if not reparatur.garantie:
        raise ValueError("Nur bei Garantiefällen; sonst werden die Teile über die Rechnung abgebucht.")
    if reparatur.teile_gebucht:
        raise ValueError("Teile sind schon gebucht.")
    anzahl = 0
    for p in reparatur.positionen.filter(art=ReparaturPosition.TEIL, artikel__typ="A").select_related("artikel"):
        Lagerbewegung.objects.create(mandant=reparatur.mandant, artikel=p.artikel, art=Bewegungsart.WERKSTATT,
                                     menge=-p.menge, bemerkung=f"Garantie {reparatur.nummer}", benutzer=benutzer)
        anzahl += 1
    reparatur.teile_gebucht = True
    reparatur.save()
    return anzahl
