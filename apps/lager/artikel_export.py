"""Artikel exportieren (Artikel & Bestand → „Exportieren“, Wunsch des Nutzers 02.12.2026).

Exportiert wird die ganze gefilterte Liste (Suche, Kategorie, nur mit Bestand, nicht aktiv), nicht nur die angezeigte Seite.
Die ersten Spalten heißen wie beim Artikelimport (Verwaltung → Artikel → Importieren), die Datei lässt sich also bearbeiten und
wieder einlesen: „EK“ ist der eingetragene EK-Preis, „VK1“–„VK3“ sind nur die fest eingetragenen VKs (leer = Aufschlag fix).
Die Spalten dahinter sind zur Information und werden beim Import nicht gelesen: aktueller EK samt Quelle, die wirksamen VKs
(fest oder EK + Aufschlag) und der Bestand des Mandanten."""
import csv
import io
from decimal import Decimal

from apps.stammdaten.models import PreisVorgabe, ek_je_artikel
from apps.stammdaten.preise import LADEN, stufenpreis

IMPORT_KOPF = ["Nummer", "Bezeichnung", "Erweiterte Bezeichnung", "Kategorie", "Hersteller", "Herstellernummer", "EAN", "EK",
               "VK1", "VK2", "VK3", "UVP", "Einheit", "Steuersatz", "Gewicht", "Garantie", "Online", "nicht aktiv", "Kostenstelle"]
INFO_KOPF = ["Typ", "EK aktuell", "EK-Quelle", "VK1 aktuell", "VK2 aktuell", "VK3 aktuell", "Bestand"]
KOPF = IMPORT_KOPF + INFO_KOPF
TEXT_SPALTEN = {"Nummer", "Herstellernummer", "EAN", "Kostenstelle", "Kategorie"}  # in Excel als Text (führende Nullen)
BLOCK = 500


def zeilen(artikel_qs, bestand: dict):
    """Eine Liste je Artikel in der Reihenfolge von KOPF; Geld und Mengen als Decimal (oder None)."""
    vorgabe = PreisVorgabe.objects.first()
    qs = artikel_qs.select_related("kategorie__eltern__eltern", "hersteller", "steuersatz").order_by("nummer")
    ergebnis, block = [], []

    def abarbeiten():
        eks = ek_je_artikel(block)
        for a in block:
            ek, quelle = eks[a.pk]
            vk = [stufenpreis(a, s, vorgabe, ek if a.typ == "A" else LADEN) for s in (1, 2, 3)]
            k = a.kategorie
            ergebnis.append([
                a.nummer, a.bezeichnung, a.bezeichnung_erweitert, (k.nummer or k.name) if k else "",
                a.hersteller.name if a.hersteller_id else "", a.herstellernummer, a.ean, a.ek_manuell, a.vk1, a.vk2, a.vk3, a.uvp,
                a.mengeneinheit, a.steuersatz.prozent if a.steuersatz_id else None, a.gewicht_kg, a.garantie_monate,
                "ja" if a.online else "nein", "ja" if a.nicht_aktiv else "nein", a.kostenstelle,
                a.get_typ_display(), ek, quelle, *vk, bestand.get(a.pk, Decimal("0"))])
        block.clear()

    for a in qs.iterator(chunk_size=BLOCK):
        block.append(a)
        if len(block) >= BLOCK:
            abarbeiten()
    if block:
        abarbeiten()
    return ergebnis


def _csv_wert(wert):
    if wert is None:
        return ""
    if isinstance(wert, Decimal):
        return f"{wert.normalize():f}".replace(".", ",") if wert != wert.to_integral_value() else f"{wert:.0f}"
    return str(wert)


def csv_export(daten) -> bytes:
    """Semikolon, Dezimalkomma, UTF-8 mit BOM – öffnet sich in Excel direkt richtig und passt zum Artikelimport."""
    puffer = io.StringIO()
    w = csv.writer(puffer, delimiter=";", lineterminator="\r\n")
    w.writerow(KOPF)
    for z in daten:
        w.writerow([_csv_wert(x) for x in z])
    return ("﻿" + puffer.getvalue()).encode("utf-8")


def xlsx_export(daten) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    buch = Workbook()
    blatt = buch.active
    blatt.title = "Artikel"
    blatt.append(KOPF)
    for zelle in blatt[1]:
        zelle.font = Font(bold=True)
    for z in blatt.iter_cols(min_col=len(IMPORT_KOPF) + 1, max_col=len(KOPF), max_row=1):
        z[0].font = Font(bold=True, italic=True)  # Info-Spalten: werden beim Import nicht gelesen
    text = {KOPF.index(n) for n in TEXT_SPALTEN}
    for z in daten:
        blatt.append([("" if x is None else str(x)) if i in text else (float(x) if isinstance(x, Decimal) else x)
                      for i, x in enumerate(z)])
    for i, name in enumerate(KOPF):
        spalte = blatt.cell(row=1, column=i + 1).column_letter
        blatt.column_dimensions[spalte].width = 45 if name in ("Bezeichnung", "Erweiterte Bezeichnung") else max(10, len(name) + 3)
        if i in text:
            for zelle in blatt[spalte][1:]:
                zelle.number_format = "@"
    blatt.freeze_panes = "B2"
    puffer = io.BytesIO()
    buch.save(puffer)
    return puffer.getvalue()
