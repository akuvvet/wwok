"""Erkennung der Lieferantenrechnung aus dem PDF-Text (reine Funktionen, alle Daten ausgedacht)."""
import io
from datetime import date
from decimal import Decimal as D

from django.test import SimpleTestCase
from reportlab.pdfgen import canvas

from .pdf_erkennung import EigeneDaten, LieferantDaten, erkenne, kommt_vor
from .rechnungseingang import pdf_text

HEUTE = date(2026, 12, 24)
MUSTER = LieferantDaten(pk=1, name="Musterhandel Technik GmbH", ust_id="DE123456789", iban="DE02120300000000202051",
                        domains=("musterhandel.example",))
NORD = LieferantDaten(pk=2, name="Nordkabel AG", ust_id="DE987654321", domains=("nordkabel.example",))
FERN = LieferantDaten(pk=3, name="Fernost Parts Ltd", domains=("fernost.example",))
EIGENE = EigeneDaten(ust_ids=("DE111222333",), ibans=("DE89370400440532013000",), namen=("Eigene Firma e.K.",),
                     domains=("eigene.example",))
ALLE = (MUSTER, NORD, FERN)

KLASSISCH = """Musterhandel Technik GmbH · Beispielweg 1 · 12345 Musterstadt
Eigene Firma e.K.
Ihre USt-ID: DE 111 222 333
Rechnung
Rechnungs-Nr.: MH-2026/0815
Rechnungsdatum: 12.12.2026
Lieferdatum: 10.12.2026
Pos Artikel Menge Einzelpreis Gesamt
1 Maus 10 100,00 1.000,00
2 Tastatur 2 117,28 234,56
Nettobetrag 1.234,56 EUR
zzgl. 19 % MwSt 234,57 EUR
Rechnungsbetrag 1.469,13 EUR
Zahlbar innerhalb von 14 Tagen netto.
Bei Zahlung bis 22.12.2026 2 % Skonto.
USt-ID: DE 123 456 789
IBAN DE02 1203 0000 0000 2020 51
"""

TABELLE = """Nordkabel AG
www.nordkabel.example
Belegnummer
B-77123
Belegdatum
03.12.2026
Netto MwSt 19 % Brutto
200,00 38,00 238,00
Fällig am 17.12.2026
"""

ENGLISCH = """Fernost Parts Ltd
billing@fernost.example
Invoice No. INV-5001
Invoice date: 2026-11-30
Subtotal 500,00 EUR
VAT 0 % 0,00 EUR
Total amount 500,00 EUR
Reverse charge
Due date: 2026-12-30
"""

GEMISCHT = """Musterhandel Technik GmbH
Rechnung Nr. 4711
Datum: 1. Dezember 2026
Nettobetrag 150,00
MwSt 19 % auf 100,00 EUR: 19,00
MwSt 7 % auf 50,00 EUR: 3,50
Gesamtbetrag 172,50
USt-ID DE123456789
"""


def lese(text, lieferanten=ALLE):
    return erkenne(text, lieferanten, EIGENE, HEUTE)


class LayoutTest(SimpleTestCase):
    def test_klassisch_mit_tausenderpunkt_skonto_und_frist(self):
        e = lese(KLASSISCH)
        self.assertEqual((e["lieferant"], e["lieferant_merkmal"]), (1, "USt-ID"))
        self.assertEqual((e["rechnungsnummer"], e["datum"]), ("MH-2026/0815", date(2026, 12, 12)))
        self.assertEqual((e["netto"], e["steuer"], e["brutto"]), (D("1234.56"), D("234.57"), D("1469.13")))
        self.assertEqual(e["faellig"], date(2026, 12, 26))
        self.assertEqual((e["skonto_prozent"], e["skonto_bis"]), (D("2"), date(2026, 12, 22)))
        self.assertEqual(e["hinweise"], [])

    def test_tabelle_mit_beschriftung_ueber_dem_wert(self):
        e = lese(TABELLE)
        self.assertEqual((e["lieferant"], e["rechnungsnummer"], e["datum"]), (2, "B-77123", date(2026, 12, 3)))
        self.assertEqual((e["netto"], e["steuer"], e["brutto"]), (D("200.00"), D("38.00"), D("238.00")))
        self.assertEqual(e["faellig"], date(2026, 12, 17))
        self.assertIsNone(e["skonto_prozent"])

    def test_englisch_ohne_steuer(self):
        e = lese(ENGLISCH)
        self.assertEqual((e["lieferant"], e["rechnungsnummer"], e["datum"]), (3, "INV-5001", date(2026, 11, 30)))
        self.assertEqual((e["netto"], e["steuer"], e["brutto"]), (D("500.00"), D("0.00"), D("500.00")))
        self.assertEqual(e["faellig"], date(2026, 12, 30))

    def test_zwei_steuersaetze_und_ausgeschriebener_monat(self):
        e = lese(GEMISCHT)
        self.assertEqual((e["rechnungsnummer"], e["datum"]), ("4711", date(2026, 12, 1)))
        self.assertEqual((e["netto"], e["steuer"], e["brutto"]), (D("150.00"), D("22.50"), D("172.50")))

    def test_netto_aus_brutto_und_steuerzeile(self):
        e = lese("Rechnungsnummer 9001\nenthaltene MwSt 7 % 7,00\nGesamtbetrag 107,00")
        self.assertEqual((e["netto"], e["steuer"], e["brutto"]), (D("100.00"), D("7.00"), D("107.00")))

    def test_spaltenkopf_mit_mehreren_datumsspalten(self):
        e = lese("Rechnungs-Nr. Rechnungsdatum Lieferdatum\nR-100200 05.12.2026 02.12.2026")
        self.assertEqual((e["rechnungsnummer"], e["datum"]), ("R-100200", date(2026, 12, 5)))


class LeerLassenTest(SimpleTestCase):
    def test_widerspruechliche_summen(self):
        e = lese("Nettobetrag 100,00\nMwSt 19 % 19,00\nRechnungsbetrag 125,00")
        self.assertEqual((e["netto"], e["steuer"], e["brutto"]), (None, None, None))
        self.assertIn("passen nicht", e["hinweise"][0])

    def test_zwei_rechnungsnummern_und_zwei_daten(self):
        e = lese("Rechnungsnummer: A-100\nzu Rechnung Nr. A-999\nRechnungsdatum 01.12.2026\nRechnungsdatum 02.12.2026")
        self.assertEqual((e["rechnungsnummer"], e["datum"]), (None, None))

    def test_datum_in_der_zukunft(self):
        self.assertIsNone(lese("Rechnungsdatum: 01.02.2027")["datum"])

    def test_unbekannter_lieferant_und_eigene_daten_treffen_nicht(self):
        eigener = LieferantDaten(pk=9, name="Eigene Firma e.K.", ust_id="DE111222333", iban="DE89370400440532013000")
        e = lese("Unbekannt GmbH\nEigene Firma e.K.\nUSt-ID DE111222333\nIBAN DE89 3704 0044 0532 0130 00\n"
                 "info@eigene.example", ALLE + (eigener,))
        self.assertIsNone(e["lieferant"])

    def test_merkmale_verschiedener_lieferanten(self):
        e = lese("USt-ID DE987654321\nIBAN DE02 1203 0000 0000 2020 51")
        self.assertIsNone(e["lieferant"])
        self.assertIn("verschiedenen", e["hinweise"][0])

    def test_name_passt_aber_fremde_ustid(self):
        e = lese("Musterhandel Technik GmbH\nUSt-ID: DE555555555")
        self.assertIsNone(e["lieferant"])
        self.assertIn("andere", e["hinweise"][0])

    def test_laengerer_name_zaehlt_und_gleiche_namen_bleiben_offen(self):
        kurz = LieferantDaten(pk=4, name="Musterhandel")
        self.assertEqual(lese("Musterhandel Technik GmbH", (kurz, MUSTER))["lieferant"], 1)
        zwilling = LieferantDaten(pk=5, name="Nordkabel AG")
        self.assertIsNone(lese("Nordkabel AG", (NORD, zwilling))["lieferant"])

    def test_freemail_ist_kein_merkmal(self):
        lf = LieferantDaten(pk=6, name="Kleinhandel Beispiel", domains=("gmx.de",))
        self.assertIsNone(lese("kontakt@gmx.de", (lf,))["lieferant"])

    def test_gutschrift(self):
        e = lese("Musterhandel Technik GmbH\nGutschrift Nr. GS-12\nBetrag brutto 119,00")
        self.assertTrue(e["gutschrift"])
        self.assertIsNone(e["brutto"])

    def test_fremdwaehrung_ohne_euro_betrag(self):
        e = lese("Invoice No 88001\nTotal amount USD 1.250,00")
        self.assertEqual((e["waehrung"], e["betrag_fremd"], e["brutto"], e["netto"]), ("USD", D("1250.00"), None, None))

    def test_scan_ohne_text(self):
        e = lese("")
        self.assertIsNone(e["brutto"])
        self.assertIn("Scan", e["hinweise"][0])

    def test_bekannte_nummern_nur_als_ganzes_wort(self):
        self.assertTrue(kommt_vor("Ihre Bestellung BE-2026-0012.", "BE-2026-0012"))
        self.assertFalse(kommt_vor("BE-2026-00123", "BE-2026-0012"))
        self.assertFalse(kommt_vor("Lieferschein abc", "abc"))


def test_pdf(text: str) -> bytes:
    """Echtes PDF mit Textebene."""
    puffer = io.BytesIO()
    c = canvas.Canvas(puffer)
    y = 800
    for zeile in text.splitlines():
        c.drawString(50, y, zeile)
        y -= 16
    c.save()
    return puffer.getvalue()


test_pdf.__test__ = False


class EchtesPdfTest(SimpleTestCase):
    def test_text_aus_erzeugtem_pdf(self):
        e = lese(pdf_text(test_pdf(KLASSISCH)))
        self.assertEqual((e["lieferant"], e["rechnungsnummer"], e["datum"]), (1, "MH-2026/0815", date(2026, 12, 12)))
        self.assertEqual((e["netto"], e["brutto"]), (D("1234.56"), D("1469.13")))
