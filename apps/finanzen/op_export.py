"""Offene Posten (Kunden) als Excel oder CSV: die ganze gefilterte Liste in der gewählten Sortierung."""
import csv
import io
from decimal import Decimal

from apps.kern.csv_text import csv_text

KOPF = ["Beleg", "Art", "Kundennr.", "Kunde", "Datum", "Fällig", "Brutto", "Bezahlt/verrechnet", "Offen", "Tage überfällig",
        "Mahnstufe"]
BREITEN = [16, 12, 12, 40, 12, 12, 12, 18, 12, 15, 11]


def werte(z) -> list:
    b = z["beleg"]
    return [b.nummer or "", b.get_art_display(), b.kunde.nummer or "", b.kunde.name1, b.belegdatum, z["faellig"], b.summe_brutto,
            z["erledigt"], z["offen"], z["ueberfaellig"] or None, z["mahnstufe"] or None]


def csv_export(zeilen) -> bytes:
    """Semikolon, Dezimalkomma, UTF-8 mit BOM – öffnet sich in Excel direkt richtig."""
    puffer = io.StringIO()
    w = csv.writer(puffer, delimiter=";", lineterminator="\r\n")
    w.writerow(KOPF)
    for z in zeilen:
        w.writerow([csv_text(x) for x in werte(z)])
    return ("﻿" + puffer.getvalue()).encode("utf-8")


def xlsx_export(zeilen) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Font
    buch = Workbook()
    blatt = buch.active
    blatt.title = "Offene Posten"
    blatt.append(KOPF)
    for zelle in blatt[1]:
        zelle.font = Font(bold=True)
    for z in zeilen:
        blatt.append(werte(z))
        for zelle, wert in zip(blatt[blatt.max_row], werte(z)):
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
