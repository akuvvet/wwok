"""Versand in Serie (Versandliste) und Packkontrolle: welche Lieferscheine heute zu versenden sind, DHL-Etiketten
nacheinander erzeugen, ein gemeinsames PDF, Versandmails und die Rückmeldung an den Shop.

Die Label selbst erzeugt unverändert dhl.label_erzeugen (wie im Einzelversand)."""
import io
import logging
import re
import time
from datetime import timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from pypdf import PdfReader, PdfWriter

from apps.shop.tracking import tracking_melden
from apps.stammdaten.models import KENNUNGEN, Artikeltyp

from . import dhl
from . import versand as vs
from .mail import SAMMELVERSAND_MAX, MailFehler
from .models import Beleg, Belegart, Position, Versand

log = logging.getLogger(__name__)

TAGE = 14  # ältere Lieferscheine ohne Versandeintrag zeigt die Liste nicht (sie sind längst anders verschickt worden)
TAGE_VERSENDET = 7  # „Zuletzt versendet“: Etiketten nachdrucken, offene Mails nachholen
ZEITLIMIT = 15  # Sekunden je Anfrage: gunicorn bricht nach 30 s ab, der Rest folgt in der nächsten Anfrage
OHNE_VERSAND = ("abhol", "ohne versand")  # Versandart enthält das: kein Paket (es gibt dafür kein eigenes Merkmal)


def _sendung_vorhanden():
    """Zwei Bedingungen: eigener Versandeintrag oder Versand über die Rechnung zu diesem Lieferschein."""
    eigene = Versand.objects.filter(beleg=OuterRef("pk"))
    rechnung = Versand.objects.filter(Q(beleg__vorgaenger=OuterRef("pk")) | Q(beleg__lieferscheine=OuterRef("pk")),
                                      beleg__art=Belegart.RECHNUNG)
    return Exists(eigene), Exists(rechnung)


def _ohne_sendung(abfrage):
    eigene, rechnung = _sendung_vorhanden()
    return abfrage.exclude(eigene).exclude(rechnung)


def _lieferscheine(mandant):
    return Beleg.objects.filter(mandant=mandant, art=Belegart.LIEFERSCHEIN, abgeschlossen=True, vorlaeufig=False)


def packpositionen(beleg) -> list:
    """Positionen, die ins Paket gehören: keine Leistungen und ESD-Keys; bei einer Gruppe die Komponenten statt des Kopfes."""
    positionen = list(beleg.positionen.select_related("artikel", "preisliste_artikel").order_by("pos", "gruppe_id", "unterpos", "pk"))
    mit_kindern = {p.gruppe_id for p in positionen if p.gruppe_id}
    return [p for p in positionen
            if p.menge > 0 and p.typ != Artikeltyp.L and p.pk not in mit_kindern and not (p.artikel and p.artikel.esd_key)]


def mailadresse(beleg) -> str:
    ap = beleg.ansprechpartner
    return (ap.email if ap and ap.email else beleg.kunde.email) or ""


def _paketteile():
    """Positionen fürs Paket als Abfrage, dieselbe Regel wie packpositionen."""
    kinder = Position.objects.filter(gruppe=OuterRef("pk"))
    return (Position.objects.filter(beleg=OuterRef("pk"), menge__gt=0).exclude(typ=Artikeltyp.L)
            .exclude(Exists(kinder)).exclude(artikel__esd_key=True))


def versandfaellig(mandant, tage: int = TAGE):
    """Abgeschlossene Lieferscheine ohne Sendung, ohne Abholung und mit mindestens einem Teil fürs Paket (als Abfrage,
    damit „Heute dran“ sie mitzählen kann)."""
    seit = timezone.now() - timedelta(days=tage)
    abfrage = _lieferscheine(mandant).filter(
        Q(abgeschlossen_am__gte=seit) | Q(abgeschlossen_am__isnull=True, belegdatum__gte=timezone.localdate(seit)))
    for wort in OHNE_VERSAND:
        abfrage = abfrage.exclude(versandart__icontains=wort)
    return (_ohne_sendung(abfrage).filter(Exists(_paketteile()))
            .select_related("kunde", "ansprechpartner").order_by("abgeschlossen_am", "pk"))


def zu_versenden(mandant, tage: int = TAGE) -> list:
    return list(versandfaellig(mandant, tage))


def zeile(beleg) -> dict:
    """Anzeige und Vorbelegung einer Zeile: Ort, Gewicht und Produkt wie im Einzelversand."""
    anschrift = vs.empfaenger_zeilen(beleg)
    ort = anschrift[-1] if anschrift else ""
    if len(anschrift) > 3 and re.fullmatch(r"[A-Z]{2}", ort):
        ort = f"{anschrift[-2]} ({ort})"
    gewicht, ohne_gewicht = beleg.artikelgewicht()
    inland, problem = True, ""
    try:
        inland = dhl.anschrift_zerlegen(beleg.versandanschrift or beleg.rechnungsanschrift)["country"] == "DEU"
    except dhl.DhlFehler as fehler:
        problem = str(fehler)
    return {"beleg": beleg, "ort": ort, "gewicht": f"{gewicht:f}".replace(".", ",") if gewicht > 0 else "",
            "ohne_gewicht": ohne_gewicht, "klein_erlaubt": inland and not ohne_gewicht,
            "produkt": Versand.produkt_vorschlag(gewicht, inland, not ohne_gewicht),
            "mail": mailadresse(beleg), "problem": problem}


def _sendungen_zum_beleg(beleg):
    """Versandeinträge, die dieselbe Ware betreffen: am Beleg selbst, an der Rechnung zum Lieferschein bzw. an den
    Lieferscheinen der Rechnung."""
    bedingung = (Q(beleg=beleg) | Q(beleg__art=Belegart.RECHNUNG, beleg__vorgaenger=beleg)
                 | Q(beleg__art=Belegart.RECHNUNG, beleg__lieferscheine=beleg))
    if beleg.art == Belegart.RECHNUNG:
        bedingung |= Q(beleg__in=_lieferscheine_der_rechnung(beleg))
    return Versand.objects.filter(bedingung)


def _lieferscheine_der_rechnung(beleg):
    return Beleg.objects.filter(Q(pk=beleg.vorgaenger_id) | Q(rechnungen=beleg), art=Belegart.LIEFERSCHEIN)


def hat_sendung(beleg) -> bool:
    return _sendungen_zum_beleg(beleg).exists()


def etikett_zum_beleg(beleg, gewicht, produkt, zweites=False):
    """DHL-Etikett im Einzelversand, unter derselben Sperre wie die Versandliste. Gibt es schon eine Sendung, nur mit
    zweites=True (ausdrücklich bestätigtes zweites Paket); ein laufender oder unklarer Kauf sperrt immer.
    Rückgabe: (Versand oder None, Fehlertext)."""
    if produkt not in dict(Versand.PRODUKTE):
        produkt = Versand.PAKET
    if gewicht is not None and gewicht <= 0:
        return None, "Das Gewicht muss größer als 0 sein."
    with transaction.atomic():
        ids = [beleg.pk]
        if beleg.art == Belegart.RECHNUNG:  # die Versandliste sperrt den Lieferschein: hier mit
            ids += list(_lieferscheine_der_rechnung(beleg).values_list("pk", flat=True))
        list(Beleg.objects.select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))
        sendungen = _sendungen_zum_beleg(beleg)
        if sendungen.filter(dienst="dhl", kauf_status__in=[Versand.LAEUFT, Versand.UNKLAR]).exists():
            return None, ("Zu diesem Beleg läuft ein DHL-Kauf oder er ist unklar – bitte im DHL-Geschäftskundenportal prüfen und "
                          "den Versandeintrag danach löschen.")
        if not zweites and sendungen.exists():
            return None, "Hat schon eine Sendung – ein zweites Paket bitte auf der Versandseite ausdrücklich bestätigen."
        if gewicht is None:
            gewicht = beleg.artikelgewicht()[0] or None
        v = Versand.objects.create(beleg=beleg, gewicht_kg=gewicht, produkt=produkt, kauf_status=Versand.LAEUFT)
    return _label_kaufen(v)


def etikett_erzeugen(mandant, beleg_id, gewicht, produkt):
    """DHL-Etikett für einen Lieferschein kaufen, höchstens einmal. Rückgabe: (Versand oder None, Fehlertext)."""
    if produkt not in dict(Versand.PRODUKTE):
        produkt = Versand.PAKET
    if gewicht is not None and gewicht <= 0:
        return None, "Das Gewicht muss größer als 0 sein."
    # Vorab unter Sperre als „läuft“ eintragen: Doppelklick, zweiter Tab oder Neuladen kaufen kein zweites Label
    with transaction.atomic():
        beleg = _lieferscheine(mandant).select_for_update().filter(pk=beleg_id).first()
        if beleg is None:
            return None, "Kein abgeschlossener Lieferschein dieses Mandanten."
        if not _ohne_sendung(Beleg.objects.filter(pk=beleg.pk)).exists():
            return None, "Hat schon eine Sendung – es wird kein zweites Etikett gekauft."
        if gewicht is None:
            gewicht = beleg.artikelgewicht()[0] or None
        v = Versand.objects.create(beleg=beleg, gewicht_kg=gewicht, produkt=produkt, kauf_status=Versand.LAEUFT)
    return _label_kaufen(v)


def _label_kaufen(v):
    """Label zum vorgemerkten Eintrag (kauf_status „läuft“) holen. Rückgabe: (Versand oder None, Fehlertext)."""
    v.kauf_status = ""  # label_erzeugen speichert bei Erfolg den ganzen Datensatz
    try:
        dhl.label_erzeugen(v)
    except Exception as fehler:
        text = str(fehler)
        # Antwort verloren: DHL kann das Label angelegt haben – Eintrag behalten, damit nichts doppelt gekauft wird
        if not isinstance(fehler, dhl.DhlFehler) or re.match(r"DHL (nicht erreichbar|meldet 5\d\d)", text):
            log.exception("DHL-Label für Beleg %s unklar", v.beleg.nummer)
            Versand.objects.filter(pk=v.pk).update(kauf_status=Versand.UNKLAR)
            return None, (f"Unklar, ob DHL das Label angelegt hat ({text}). Bitte im DHL-Geschäftskundenportal prüfen und den "
                          "Versandeintrag am Beleg danach löschen.")
        Versand.objects.filter(pk=v.pk).delete()
        return None, text
    return v, ""


def mail_nachholen(versand_id, benutzer, stand: dict):
    """Offene Versandmail unter Sperre der Sendung. Rückgabe wie mail_senden; None = inzwischen schon gesendet."""
    with transaction.atomic():
        v = Versand.objects.select_for_update().defer("label").filter(pk=versand_id).first()
        if v is None or v.mail_gesendet:
            return None
        return mail_senden(v, benutzer, stand)


def mail_senden(versand, benutzer, stand: dict):
    """Versandmail innerhalb der Grenze des Mailanbieters. stand["mails"] zählt die Versuche des Laufs.
    Rückgabe: (gesendet, Text); nicht gesendete erscheinen in der Liste als „Mail offen“."""
    an = mailadresse(versand.beleg)
    if not an:
        return False, "keine E-Mail-Adresse"
    if stand["mails"] >= SAMMELVERSAND_MAX:
        return False, f"Mail offen: höchstens {SAMMELVERSAND_MAX} Mails je Lauf"
    stand["mails"] += 1
    try:
        vs.versandmail_senden(versand, an, benutzer)
    except MailFehler as fehler:
        return False, f"Mail offen: {fehler}"
    return True, f"Mail an {an}"


def lauf_beginnen(auftraege: list, mail: bool) -> dict:
    """auftraege: [(beleg_id, Gewicht als Text, Produkt)]. Der Stand ist JSON-fähig (liegt in der Sitzung)."""
    return {"offen": [list(a) for a in auftraege], "zeilen": [], "mail": bool(mail), "mails": 0}


def lauf_fortsetzen(mandant, stand: dict, benutzer, zahl, zeitlimit: float = ZEITLIMIT) -> dict:
    """Arbeitet offene Zeilen ab, bis das Zeitlimit erreicht ist (mindestens eine). Ein Fehler stoppt die anderen nicht.
    zahl: Funktion, die den Gewichtstext in Decimal umwandelt."""
    start = time.monotonic()
    while stand["offen"]:
        beleg_id, gewicht_text, produkt = stand["offen"].pop(0)
        beleg = Beleg.objects.filter(pk=beleg_id, mandant=mandant).select_related("kunde").first()
        eintrag = {"beleg_id": beleg_id, "nummer": (beleg.nummer if beleg else "") or "–",
                   "kunde": beleg.kunde.name1 if beleg else "", "ok": False, "text": "", "versand_id": None,
                   "mail": "", "mail_offen": False, "shop": "", "shop_ok": True}
        stand["zeilen"].append(eintrag)
        try:
            v, fehler = etikett_erzeugen(mandant, beleg_id, zahl(gewicht_text), produkt)
            if v is None:
                eintrag["text"] = fehler
            else:
                eintrag.update(ok=True, versand_id=v.pk, text=f"Sendungsnummer {v.sendungsnummer}")
                if (meldung := tracking_melden(v)) is not None:
                    eintrag["shop_ok"], eintrag["shop"] = meldung
                if stand["mail"]:
                    gesendet, eintrag["mail"] = mail_senden(v, benutzer, stand)
                    eintrag["mail_offen"] = not gesendet
        except Exception as f:  # eine fehlerhafte Zeile darf den Lauf nicht abbrechen; das Label bleibt, falls schon gekauft
            log.exception("Versandliste: Lieferschein %s", beleg_id)
            eintrag["text"] = f"{eintrag['text']} – Fehler: {f}".lstrip(" –")
        if time.monotonic() - start >= zeitlimit:
            break
    return stand


def versendet(mandant) -> list:
    """DHL-Sendungen der letzten Tage zu Lieferscheinen, für Nachdruck, offene Mails und die Shop-Rückmeldung."""
    seit = timezone.localdate() - timedelta(days=TAGE_VERSENDET)
    return list(Versand.objects.filter(beleg__mandant=mandant, beleg__art=Belegart.LIEFERSCHEIN, dienst="dhl",
                                       versendet_am__gte=seit)
                .select_related("beleg__kunde", "beleg__ansprechpartner", "beleg__mandant")
                .defer("label").order_by("-pk")[:200])  # die Etikett-PDFs braucht die Liste nicht


def auswahl(mandant, ids) -> list:
    """Versendungen des Mandanten zu Lieferscheinen, in der Reihenfolge der IDs."""
    ids = [int(i) for i in ids if str(i).isdigit()]
    treffer = {v.pk: v for v in Versand.objects.filter(pk__in=ids, beleg__mandant=mandant, beleg__art=Belegart.LIEFERSCHEIN,
                                                        dienst="dhl")
               .select_related("beleg__kunde", "beleg__ansprechpartner", "beleg__mandant")}
    return [treffer[i] for i in dict.fromkeys(ids) if i in treffer]


def sammel_pdf(versendungen: list):
    """Alle Etiketten in einer Datei. Rückgabe: (PDF oder None, Belegnummern ohne lesbares Etikett)."""
    ziel, gedruckt, fehler = PdfWriter(), [], []
    for v in versendungen:
        if v.kauf_status or (not v.label and not v.sendungsnummer):
            fehler.append(v.beleg.nummer)
            continue
        try:
            quelle = PdfReader(io.BytesIO(bytes(v.label) if v.label else vs.aufkleber_pdf(v)))
            for seite in quelle.pages:
                ziel.add_page(seite)
            gedruckt.append(v.pk)
        except Exception:
            log.exception("Etikett der Versendung %s nicht lesbar", v.pk)
            fehler.append(v.beleg.nummer)
    if not gedruckt:
        return None, fehler
    puffer = io.BytesIO()
    ziel.write(puffer)
    Versand.objects.filter(pk__in=gedruckt).update(gedruckt_am=timezone.now())  # am Beleg sichtbar: Label gedruckt
    return puffer.getvalue(), fehler


def packliste(beleg) -> list:
    """Sollmengen und die Codes, unter denen eine Position beim Scannen erkannt wird (JSON-fähig)."""
    liste = []
    for p in packpositionen(beleg):
        quelle = p.artikel or p.preisliste_artikel
        codes = [getattr(quelle, feld, "") for feld in ("nummer", "bestellnummer", "herstellernummer", *KENNUNGEN)] if quelle else []
        menge = p.menge.quantize(Decimal("1")) if p.menge == p.menge.to_integral_value() else p.menge.normalize()
        liste.append({"id": p.pk, "nummer": p.artikel.nummer if p.artikel else "", "bezeichnung": p.bezeichnung,
                      "menge": float(menge), "codes": list(dict.fromkeys(str(c).strip() for c in codes if c and str(c).strip()))})
    return liste
