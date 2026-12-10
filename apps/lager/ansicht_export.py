"""„Artikel & Bestand“ so exportieren oder kopieren, wie die Tabelle sie zeigt (Wunsch des Nutzers 04.12.2026): dieselben Spalten,
dieselbe Sortierung, die ganze gefilterte Liste (nicht nur die angezeigte Seite).

Anders als der Artikel-Export (artikel_export.py, Spalten wie beim Artikelimport) ist das eine reine Ansicht zum Weiterarbeiten in
Excel. Artikel- und Herstellernummer bleiben Text (führende Nullen, lange Ziffernfolgen)."""
import csv
import io
from decimal import Decimal

from .artikel_export import _csv_wert

ONLINE_TEXT = {"ja": "ja", "nein": "nein", "verdeckt": "verdeckt"}


def kopf(standard_vk) -> list:
    return ["Artikel", "Bezeichnung", "Herst.-Nr.", "Kategorie", "Onl.", f"VK{standard_vk} netto", "Lager", "Res.", "Frei", "Rep.", "EK netto", "Update"]


TEXT_SPALTEN = (0, 1, 2, 3, 4)


def werte(z) -> list:
    """Eine Tabellenzeile als Werte: Zahlen als Decimal, Update als Datum (ohne Uhrzeit)."""
    a = z["artikel"]
    update = z["update"]
    if update is not None and hasattr(update, "date"):
        from django.utils import timezone
        update = timezone.localtime(update).date() if timezone.is_aware(update) else update.date()
    return [a.nummer, a.bezeichnung, a.herstellernummer or "", z.get("kategorie_pfad", ""), ONLINE_TEXT.get(z["online"][0], z["online"][0]),
            z["vk"], z["bestand"], z["reserviert"], z["verfuegbar"], z["reparatur"] or None, z["ek"], update]


def _text_wert(wert):
    if hasattr(wert, "strftime"):
        return wert.strftime("%d.%m.%Y")
    return _csv_wert(wert)


def csv_ansicht(zeilen, standard_vk) -> bytes:
    """Semikolon, Dezimalkomma, UTF-8 mit BOM – öffnet sich in Excel direkt richtig."""
    puffer = io.StringIO()
    w = csv.writer(puffer, delimiter=";", lineterminator="\r\n")
    w.writerow(kopf(standard_vk))
    for z in zeilen:
        w.writerow([_text_wert(x) for x in werte(z)])
    return ("﻿" + puffer.getvalue()).encode("utf-8")


def text_ansicht(zeilen, standard_vk) -> str:
    """Für die Zwischenablage: Tabulator zwischen den Spalten – lässt sich direkt in Excel oder eine Mail einfügen."""
    def sauber(t):
        return str(t).replace("\t", " ").replace("\r", " ").replace("\n", " ")
    reihen = ["\t".join(kopf(standard_vk))]
    reihen += ["\t".join(sauber(_text_wert(x)) for x in werte(z)) for z in zeilen]
    return "\r\n".join(reihen) + "\r\n"


def xlsx_ansicht(zeilen, standard_vk) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    buch = Workbook()
    blatt = buch.active
    blatt.title = "Artikel & Bestand"
    namen = kopf(standard_vk)
    blatt.append(namen)
    for zelle in blatt[1]:
        zelle.font = Font(bold=True)
    for z in zeilen:
        blatt.append([("" if x is None else str(x)) if i in TEXT_SPALTEN else (float(x) if isinstance(x, Decimal) else x)
                      for i, x in enumerate(werte(z))])
    breiten = [12, 55, 22, 40, 9, 12, 9, 9, 9, 9, 12, 12]
    for i, breite in enumerate(breiten):
        spalte = blatt.cell(row=1, column=i + 1).column_letter
        blatt.column_dimensions[spalte].width = breite
        for zelle in blatt[spalte][1:]:
            if i in TEXT_SPALTEN:
                zelle.number_format = "@"
            elif i == 11:
                zelle.number_format = "DD.MM.YYYY"
            elif i in (5, 10):
                zelle.number_format = "#,##0.00"
    blatt.freeze_panes = "B2"
    blatt.auto_filter.ref = blatt.dimensions
    puffer = io.BytesIO()
    buch.save(puffer)
    return puffer.getvalue()
