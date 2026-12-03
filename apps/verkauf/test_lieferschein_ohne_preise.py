"""Hinweis des Nutzers 03.12.2026: Auf dem Lieferschein dürfen nur Position, Bezeichnung und Menge stehen – keine Preise, keine
Summen. Die Rechnung druckt Preise wie bisher."""
import io
from decimal import Decimal as D

from django.test import TestCase
from pypdf import PdfReader

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Kunde, Steuersatz

from .models import Beleg, Belegart, Position
from .pdf import beleg_pdf


class LieferscheinOhnePreiseTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.kunde = Kunde.objects.create(nummer="1000", name1="Muster GmbH")
        self.maus = Artikel.objects.create(nummer="M1", bezeichnung="Funkmaus", steuersatz=Steuersatz.objects.get(nummer=1),
                                           vk1=D("123.45"))

    def text(self, art):
        b = Beleg.objects.create(mandant=self.m, art=art, kunde=self.kunde, nummer=f"{art}-1", versandkosten=D("4.90"))
        Position.objects.create(beleg=b, artikel=self.maus, bezeichnung="Funkmaus", menge=D("3"), einzelpreis=D("123.45"))
        b.berechne()
        return " ".join(PdfReader(io.BytesIO(beleg_pdf(b))).pages[0].extract_text().split())

    def test_lieferschein_ohne_preise_und_summen(self):
        for art in (Belegart.LIEFERSCHEIN, Belegart.NACHLIEFERSCHEIN):
            text = self.text(art)
            self.assertIn("Funkmaus", text)
            self.assertIn("Menge", text)
            for verboten in ("123,45", "370,35", "Preis", "Netto", "Summe netto", "Umsatzsteuer", "Gesamtbetrag", "4,90"):
                self.assertNotIn(verboten, text, (art, verboten))

    def test_rechnung_weiter_mit_preisen(self):
        text = self.text(Belegart.RECHNUNG)
        self.assertIn("123,45", text)
        self.assertIn("Gesamtbetrag", text)
