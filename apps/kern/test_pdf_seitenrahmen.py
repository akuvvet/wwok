"""Seitenrahmen der PDFs (Wunsch des Nutzers 02.12.2026): Folgeseiten haben denselben Firmenkopf (Logo) und Fuß wie die erste
Seite, die Seitenzahl lautet „Seite 1/2“, „Seite 2/2“."""
import io
from decimal import Decimal

from django.test import TestCase
from pypdf import PdfReader

from apps.einkauf.models import Bestellung, BestellPosition
from apps.einkauf.pdf import bestellung_pdf
from apps.stammdaten.models import Kunde, Lieferant
from apps.verkauf.models import Beleg, Belegart, Position
from apps.verkauf.pdf import beleg_pdf

from .models import Mandant
from .testhilfe import mit_logo


def bilder(seite) -> int:
    xobj = seite.get("/Resources", {}).get("/XObject") or {}
    return sum(1 for o in xobj.values() if o.get_object().get("/Subtype") == "/Image")


def schriften(reader) -> set:
    namen = set()
    for seite in reader.pages:
        for f in (seite.get("/Resources", {}).get("/Font") or {}).values():
            f = f.get_object()
            eingebettet = any(k in (f.get("/FontDescriptor") or {}) for k in ("/FontFile", "/FontFile2", "/FontFile3"))
            if f.get("/Subtype") == "/Type0":
                d = f["/DescendantFonts"][0].get_object().get("/FontDescriptor") or {}
                eingebettet = any(k in d for k in ("/FontFile", "/FontFile2", "/FontFile3"))
            namen.add((str(f.get("/BaseFont")), eingebettet))
    return namen


class SeitenrahmenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", strasse="Hauptstr. 1", plz="42651",
                                        ort="Solingen", telefon="0212 1", email="info@example.test")
        self.k = Kunde.objects.create(nummer="1", name1="Muster GmbH")

    def angebot(self, positionen):
        b = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=self.k)
        for i in range(positionen):
            Position.objects.create(beleg=b, bezeichnung=f"Dienstleistung {i}", einzelpreis=Decimal("10"))
        return b

    def test_folgeseiten_mit_logo_fuss_und_seite_x_von_y(self):
        with mit_logo(self.m):
            reader = PdfReader(io.BytesIO(beleg_pdf(self.angebot(60))))
        self.assertGreaterEqual(len(reader.pages), 2)
        gesamt = len(reader.pages)
        for nr, seite in enumerate(reader.pages, start=1):
            text = seite.extract_text()
            self.assertIn(f"Seite {nr}/{gesamt}", text)
            self.assertIn("OKAY Computer · Hauptstr. 1 · 42651 Solingen", text)  # Fuß
            self.assertEqual(bilder(seite), 1, f"Logo fehlt auf Seite {nr}")
        self.assertNotIn("Muster GmbH", reader.pages[1].extract_text())  # Anschrift nur auf der ersten Seite

    def test_eine_seite_heisst_seite_1_von_1_mit_belegnummer(self):
        b = self.angebot(1)
        b.nummer = "AN2026-00001"
        b.save(update_fields=["nummer"])
        text = PdfReader(io.BytesIO(beleg_pdf(b))).pages[0].extract_text()
        self.assertIn("Angebot AN2026-00001 · Seite 1/1", text)

    def test_ohne_logo_beginnt_inhalt_oben(self):
        reader = PdfReader(io.BytesIO(beleg_pdf(self.angebot(1))))
        self.assertEqual(bilder(reader.pages[0]), 0)
        self.assertIn("Seite 1/1", reader.pages[0].extract_text())

    def test_bestellung_folgeseiten(self):
        lf = Lieferant.objects.create(nummer="L1", name1="Techdata GmbH")
        b = Bestellung.objects.create(mandant=self.m, lieferant=lf, nummer="BE2026-00001")
        for i in range(60):
            BestellPosition.objects.create(bestellung=b, bezeichnung=f"Teil {i}", menge=Decimal("1"), ek=Decimal("5"))
        with mit_logo(self.m):
            reader = PdfReader(io.BytesIO(bestellung_pdf(b)))
        gesamt = len(reader.pages)
        self.assertGreaterEqual(gesamt, 2)
        for nr, seite in enumerate(reader.pages, start=1):
            self.assertIn(f"Seite {nr}/{gesamt}", seite.extract_text())
            self.assertEqual(bilder(seite), 1)

    def test_alle_schriften_eingebettet(self):
        """PDF/A (E-Rechnung) verlangt eingebettete Schriften."""
        for name, eingebettet in schriften(PdfReader(io.BytesIO(beleg_pdf(self.angebot(3))))):
            self.assertTrue(eingebettet, name)
