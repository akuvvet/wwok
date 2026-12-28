"""„Alle Belege“: Filter der Liste und die Sammelaktionen zur Mehrfachauswahl (Auftrag 24.12.2026): gemeinsam drucken,
gemeinsam mailen und die gefilterte Liste als Excel/CSV. Gedruckt und gemailt wird jeder Beleg genau wie einzeln; was einzeln
gesperrt ist (vorläufig, Bestand reicht nicht), wird übersprungen und mit Grund gemeldet (README 18)."""
import csv
import io
import logging
from datetime import date, timedelta
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from pypdf import PdfReader, PdfWriter

from apps.kern.csv_text import csv_text
from apps.kern.zeitlimit import ABSCHNITT, Zeitlimit

from .mail import SAMMELVERSAND_MAX, MailFehler, adressen, beleg_senden, vorschlag
from .models import Beleg, Belegart, MailVersand

log = logging.getLogger(__name__)

AUSWAHL_MAX = 100  # je Lauf; eine Seite der Liste hat 50 Zeilen
SCHON_GESENDET = timedelta(minutes=10)  # so lange geht derselbe Beleg nicht noch einmal an dieselbe Adresse


def filtern(mandant, parameter) -> dict:
    """Die Belege des Mandanten nach den Filtern der Liste (parameter = request.GET). Rückgabe: „liste“ (ungeordnet) und die
    wirksamen Filterwerte."""
    # leere, vollständig übernommene Bestellung: ausgeblendet (Entscheidung des Nutzers 03.12.2026)
    liste = Beleg.objects.filter(positionen__isnull=False, mandant=mandant).distinct().select_related("kunde").prefetch_related("umwandlungen")
    q = parameter.get("q", "").strip()
    for wort in q.split():
        # Auch in den Positionen suchen: die Bezeichnung IM BELEG (die steht auf dem Papier und kann von Hand
        # geändert sein) sowie Nummer und Bezeichnung des Stammartikels – nach einer Umbenennung fände man den
        # Beleg sonst unter dem heutigen Artikelnamen nicht mehr. Positionen vom Typ P (Preislistenartikel ohne
        # eigenen Artikel) haben kein `artikel` und sind über positionen__bezeichnung abgedeckt.
        liste = liste.filter(Q(nummer__icontains=wort) | Q(umwandlungen__von_nummer__icontains=wort) | Q(kunde__name1__icontains=wort) | Q(kunde__nummer__icontains=wort)
                             | Q(referenz__icontains=wort)
                             | Q(positionen__bezeichnung__icontains=wort)
                             | Q(positionen__artikel__nummer__icontains=wort) | Q(positionen__artikel__bezeichnung__icontains=wort))
    art = parameter.get("art", "")
    if art in Belegart.values:
        liste = liste.filter(art=art)
    # Aufruf ohne Filter (z. B. über das Menü): Status „alle“, Belege der letzten 30 Tage (Wunsch des Nutzers 28.12.2026). Ein geleertes Feld zeigt alles;
    # Links mit eigenen Filtern (Dashboard, globale Suche) bleiben unbegrenzt.
    standard_30 = not any(k not in ("seite", "pos") for k in parameter)  # „pos“ markiert nur eine Zeile, es filtert nicht
    status = parameter.get("status", "")
    if status == "offen":
        liste = liste.filter(abgeschlossen=False)
    elif status == "abgeschlossen":
        liste = liste.filter(abgeschlossen=True)
    elif status == "dashboard" and art in (Belegart.AUFTRAG, Belegart.ANGEBOT):
        # genau die Regel der Dashboard-Kachel (offene Kundenbestellungen bzw. offene Angebote)
        from apps.kern import dashboard
        regel = (dashboard.kundenbestellungen_offen(mandant) if art == Belegart.AUFTRAG
                 else dashboard.angebote_offen(mandant, timezone.localdate()))
        liste = liste.filter(pk__in=regel.order_by().values("pk"))
    zahlung = parameter.get("zahlung", "")  # eigener Parameter: status=offen bedeutet „Entwurf“
    if zahlung in ("offen", "bezahlt"):
        from apps.finanzen.anzahlung import status_je_proforma
        pfs = list(liste.filter(art=Belegart.PROFORMA, abgeschlossen=True).exclude(folgebelege__art=Belegart.PROFORMA_STORNO)
                   .exclude(folgebelege__art=Belegart.RECHNUNG).order_by())
        codes = ("offen", "teilbezahlt") if zahlung == "offen" else ("bezahlt", "ueberzahlt")
        liste = liste.filter(pk__in=[pk for pk, st in status_je_proforma(pfs).items() if st["code"] in codes])
    erweitert = erweitert_filtern(mandant, parameter)
    for bedingung in erweitert.pop("bedingungen"):
        liste = liste.filter(bedingung)
    if erweitert["ohne_storno"]:
        liste = liste.exclude(art=Belegart.PROFORMA_STORNO).exclude(art=Belegart.PROFORMA, folgebelege__art=Belegart.PROFORMA_STORNO)
    datumsfeld = DATUMSARTEN[erweitert["datumsart"]][1]
    zeitraum = {}
    zeitraum_standard = {"von": (timezone.localdate() - timedelta(days=30)).isoformat()} if standard_30 else {}
    for feld, bedingung in (("von", datumsfeld + "__gte"), ("bis", datumsfeld + "__lte")):
        wert = parameter.get(feld, zeitraum_standard.get(feld, ""))
        try:
            if wert:
                liste = liste.filter(**{bedingung: date.fromisoformat(wert)})
        except ValueError:
            wert = ""
        zeitraum[feld] = wert
    return {"liste": liste, "q": q, "art": art, "status": status, "zahlung": zahlung, "von": zeitraum["von"],
            "bis": zeitraum["bis"], "standard_30": standard_30, "erweitert": erweitert}


# Erweiterte Suche (Wunsch des Nutzers 25.12.2026, Vorbild: Belegsuche in Mention). Jedes Feld schränkt zusätzlich ein.
TEXTFELDER = {
    "artikel": ("Artikel-Nr. oder Bezeichnung in den Positionen",
                lambda w: Q(positionen__artikel__nummer__icontains=w) | Q(positionen__artikel__bezeichnung__icontains=w)
                | Q(positionen__bezeichnung__icontains=w)),
    "seriennr": ("Seriennummer", lambda w: Q(positionen__seriennummern__nummer__icontains=w)),
    "sendung": ("Sendungsnummer (Paket)", lambda w: Q(versendungen__sendungsnummer__icontains=w)),
    "referenz": ("Kunden-Bestellnr. / Referenz", lambda w: Q(referenz__icontains=w)),
    "kategorie": ("Artikelkategorie", lambda w: Q(positionen__artikel__kategorie__name__icontains=w)),
    "hersteller": ("Hersteller", lambda w: Q(positionen__artikel__hersteller__name__icontains=w)),
}
DATUMSARTEN = {"beleg": ("Belegdatum", "belegdatum"), "angelegt": ("angelegt am", "angelegt_am__date"),
               "termin": ("Liefertermin", "liefertermin")}


def erweitert_filtern(mandant, parameter) -> dict:
    """Werte und Bedingungen der erweiterten Suche; „aktiv“ zählt die gesetzten Felder (für die Anzeige am Aufklapper)."""
    werte = {k: parameter.get(k, "").strip()[:100] for k in TEXTFELDER}
    bedingungen = [TEXTFELDER[k][1](w) for k, w in werte.items() if w]
    bearbeiter = parameter.get("bearbeiter", "")
    if bearbeiter.isdigit():
        bedingungen.append(Q(bearbeiter_id=int(bearbeiter)))
    else:
        bearbeiter = ""
    zb = parameter.get("zb", "")
    if zb.isdigit():
        bedingungen.append(Q(zahlungsbedingung_id=int(zb)))
    else:
        zb = ""
    datumsart = parameter.get("datumsart", "beleg")
    datumsart = datumsart if datumsart in DATUMSARTEN else "beleg"
    ohne_storno = parameter.get("ohne_storno") == "1"
    aktiv = sum(1 for w in werte.values() if w) + bool(bearbeiter) + bool(zb) + (datumsart != "beleg") + ohne_storno
    return {**werte, "bearbeiter": bearbeiter, "zb": zb, "datumsart": datumsart, "ohne_storno": ohne_storno,
            "aktiv": aktiv, "bedingungen": bedingungen}


def erweitert_auswahl(mandant) -> dict:
    """Auswahllisten der erweiterten Suche: nur Bearbeiter und Zahlungsbedingungen, die beim Mandanten vorkommen."""
    from django.contrib.auth import get_user_model
    from apps.stammdaten.models import Zahlungsbedingung
    belege = Beleg.objects.filter(mandant=mandant).order_by()
    return {"bearbeiter_liste": get_user_model().objects.filter(pk__in=belege.values("bearbeiter_id")).order_by("username"),
            "zb_liste": Zahlungsbedingung.objects.filter(pk__in=belege.values("zahlungsbedingung_id")).order_by("bezeichnung"),
            "textfelder": TEXTFELDER, "datumsarten": [(k, v[0]) for k, v in DATUMSARTEN.items()]}


def auswahl(mandant, ids) -> list:
    """Die angehakten Belege des Mandanten in der Reihenfolge der Liste; fremde und unbekannte IDs fallen weg."""
    ids = list(dict.fromkeys(int(i) for i in ids if str(i).isdigit()))
    treffer = {b.pk: b for b in Beleg.objects.filter(mandant=mandant, pk__in=ids)
               .select_related("mandant", "kunde", "ansprechpartner", "ansprechpartner__anrede")}
    return [treffer[i] for i in ids if i in treffer]


def bezeichnung(beleg) -> str:
    return beleg.nummer or f"{beleg.get_art_display()} (ohne Nummer)"


# ---- Gemeinsam drucken ----------------------------------------------------------------------------

def druckgrund(beleg) -> str:
    """Grund, warum der Beleg nicht gedruckt werden darf (dieselben Sperren wie im Einzeldruck); leer = erlaubt."""
    from apps.lager.services import druckhindernis
    try:
        beleg.vorlaeufig_sperre("Das PDF geht")
    except ValueError as fehler:
        return str(fehler)
    return druckhindernis(beleg)


def gemeinsames_pdf(belege: list):
    """Alle Belege in einer Datei, jeder wie im Einzeldruck (abgeschlossene Rechnungen/Gutschriften aus dem E-Rechnungs-Archiv).
    Die Belege müssen druckbar sein (druckgrund). Rückgabe: (PDF oder None, [(Beleg, Grund)] für nicht erzeugbare)."""
    from .zugferd import beleg_pdf_mit_xml
    ziel, fehler, seiten = PdfWriter(), [], 0
    for b in belege:
        try:
            b.arbeitsstand_beenden()  # wie im Einzelweg (Altdaten)
            quelle = PdfReader(io.BytesIO(beleg_pdf_mit_xml(b)[0]))
            for seite in quelle.pages:
                ziel.add_page(seite)
                seiten += 1
        except Exception:
            log.exception("Gemeinsam drucken: Beleg %s", b.pk)
            fehler.append((b, "PDF konnte nicht erzeugt werden."))
    if not seiten:
        return None, fehler
    puffer = io.BytesIO()
    ziel.write(puffer)
    return puffer.getvalue(), fehler


# ---- Gemeinsam mailen -----------------------------------------------------------------------------

def mailgrund(beleg) -> str:
    """Grund, warum der Beleg nicht gemailt werden kann (ohne die Empfängeradresse)."""
    if grund := druckgrund(beleg):
        return grund
    if not beleg.nummer:
        return "Erst abschließen und nummerieren, dann versenden."
    if not beleg.positionen.exists():
        return "Ein Beleg ohne Position kann nicht versendet werden."
    return ""


def mail_beginnen(belege: list) -> dict:
    """Stand eines Laufs (JSON-fähig, liegt in der Sitzung)."""
    return {"offen": [b.pk for b in belege], "zeilen": [], "versuche": 0}


def eben_gesendet(beleg, an: str) -> bool:
    """Laut Mailprotokoll gerade erst erfolgreich an dieselben Empfänger gegangen (zweiter Tab, erneutes Absenden)?"""
    return MailVersand.objects.filter(beleg=beleg, bezug="", erfolgreich=True, an=", ".join(adressen(an)),
                                      zeitpunkt__gte=timezone.now() - SCHON_GESENDET).exists()


def _beleg_mailen(b, zeile, stand, benutzer):
    if grund := mailgrund(b):
        zeile["text"] = grund
        return
    b.arbeitsstand_beenden()  # wie im Einzelweg (Altdaten)
    an, betreff, text = vorschlag(b)
    if not adressen(an):
        zeile["text"] = "Keine E-Mail-Adresse beim Kunden bzw. Ansprechpartner."
        return
    with transaction.atomic():
        Beleg.objects.select_for_update().get(pk=b.pk)  # Sperre gegen gleichzeitiges Doppelsenden
        if eben_gesendet(b, an):
            zeile["text"] = "Eben schon gesendet – nicht noch einmal."
        elif stand["versuche"] >= SAMMELVERSAND_MAX:
            zeile.update(rest=True, text=f"Noch nicht gesendet: höchstens {SAMMELVERSAND_MAX} Mails je Lauf.")
        else:
            stand["versuche"] += 1
            try:  # innerhalb der Transaktion fangen, sonst ginge der Protokolleintrag verloren
                versand = beleg_senden(b, an, betreff, text, benutzer=benutzer)
            except MailFehler as fehler:
                zeile["text"] = str(fehler)
            else:
                zeile.update(ok=True, text=" ".join([f"Gesendet an {versand.an}", *(f"– {h}" for h in versand.bildhinweise)]))


def mail_fortsetzen(mandant, stand: dict, benutzer=None, sichern=lambda: None, zeitlimit=None) -> dict:
    """Jeder Beleg als eigene Mail an seinen Empfänger mit dem Vorschlagstext; höchstens SAMMELVERSAND_MAX Versuche je Lauf.
    Arbeitet bis zum Zeitlimit (mindestens einen Beleg), der Rest bleibt in stand["offen"]; sichern() läuft vor und nach jedem
    Beleg, damit auch nach einem Abbruch nichts doppelt rausgeht. Zeilen: beleg_id, nummer, kunde, ok, rest (nur wegen der
    Grenze offen), text."""
    uhr = Zeitlimit(ABSCHNITT if zeitlimit is None else zeitlimit)
    while stand["offen"]:
        treffer = auswahl(mandant, [stand["offen"].pop(0)])
        if not treffer:
            continue
        b = treffer[0]
        zeile = {"beleg_id": b.pk, "nummer": bezeichnung(b), "kunde": b.kunde.name1, "ok": False, "rest": False,
                 "text": "Unterbrochen – bitte im Mailprotokoll am Beleg prüfen, ob die Mail rausging."}
        stand["zeilen"].append(zeile)
        sichern()
        zeile["text"] = ""
        try:
            _beleg_mailen(b, zeile, stand, benutzer)
        except Exception as fehler:  # ein Beleg darf den Lauf nicht abbrechen
            log.exception("Gemeinsam mailen: Beleg %s", b.pk)
            zeile["text"] = f"Fehler: {fehler}"
        sichern()
        if uhr.abgelaufen():
            break
    return stand


# ---- Export ---------------------------------------------------------------------------------------

KOPF = ["Beleg", "Art", "Datum", "Kundennr.", "Kunde", "Referenz", "Status", "Netto", "Brutto"]
BREITEN = [16, 16, 12, 12, 40, 24, 22, 12, 12]


def export_zeilen(mandant, parameter) -> list:
    """Die ganze gefilterte Liste (nicht nur die angezeigte Seite), in der Reihenfolge der Liste."""
    from apps.finanzen.anzahlung import status_je_proforma
    belege = list(filtern(mandant, parameter)["liste"].order_by("-belegdatum", "-id"))
    zahlstatus = status_je_proforma(belege)
    zeilen = []
    for b in belege:
        status = zahlstatus.get(b.pk)
        if status and status["code"] != "entwurf":
            status = status["text"]
        else:
            status = "abgeschlossen" if b.abgeschlossen else "nicht abgeschlossen"
        zeilen.append([b.nummer or "", b.get_art_display(), b.belegdatum, b.kunde.nummer or "", b.kunde.name1, b.referenz, status,
                       b.summe_netto, b.summe_brutto])
    return zeilen


def csv_export(zeilen) -> bytes:
    """Semikolon, Dezimalkomma, UTF-8 mit BOM – öffnet sich in Excel direkt richtig."""
    puffer = io.StringIO()
    w = csv.writer(puffer, delimiter=";", lineterminator="\r\n")
    w.writerow(KOPF)
    for zeile in zeilen:
        w.writerow([csv_text(x) for x in zeile])
    return ("﻿" + puffer.getvalue()).encode("utf-8")


def xlsx_export(zeilen) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    buch = Workbook()
    blatt = buch.active
    blatt.title = "Belege"
    blatt.append(KOPF)
    for zelle in blatt[1]:
        zelle.font = Font(bold=True)
    for zeile in zeilen:
        blatt.append(zeile)
        for zelle, wert in zip(blatt[blatt.max_row], zeile):
            if isinstance(wert, str):
                zelle.data_type = "s"  # Namen wie „=…“ bleiben Text, keine Formel
            elif isinstance(wert, Decimal):
                zelle.number_format = "#,##0.00"
            elif hasattr(wert, "strftime"):
                zelle.number_format = "DD.MM.YYYY"
    for i, breite in enumerate(BREITEN):
        blatt.column_dimensions[blatt.cell(row=1, column=i + 1).column_letter].width = breite
    blatt.freeze_panes = "B2"
    blatt.auto_filter.ref = blatt.dimensions
    puffer = io.BytesIO()
    buch.save(puffer)
    return puffer.getvalue()
