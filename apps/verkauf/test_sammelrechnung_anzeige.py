"""Sammelrechnung in Rechnungskopf und Kundenkarte (Wunsch des Nutzers 24.12.2026): alle Lieferscheine im Kopf,
berechnete Lieferscheine aufklappbar unter ihrer Rechnung, Summe der markierten Lieferscheine."""
from datetime import date

from django.test import TestCase, override_settings
from django.urls import reverse

from . import test_sammelrechnung as vorlage  # Modul statt Klasse importieren, sonst laufen deren Tests hier doppelt
from .models import Belegart, rechnung_aus_lieferscheinen


@override_settings(SECURE_SSL_REDIRECT=False)
class SammelrechnungAnzeigeTest(TestCase):
    lieferschein = vorlage.SammelrechnungUndLoeschenTest.lieferschein

    def setUp(self):
        vorlage.SammelrechnungUndLoeschenTest.setUp(self)
        self.ls1 = self.lieferschein(menge="2", datum=date(2026, 3, 1))
        self.ls2 = self.lieferschein(menge="3", datum=date(2026, 3, 5))
        self.r = rechnung_aus_lieferscheinen([self.ls2, self.ls1])
        self.r.abschliessen()

    def karte(self, **filter):
        return self.client.get(reverse("verkauf:kunde", args=[self.kunde.pk]), filter)

    def test_kopf_zeigt_alle_lieferscheine(self):
        antwort = self.client.get(reverse("verkauf:beleg", args=[self.r.pk]))
        self.assertContains(antwort, "aus 2 Lieferscheinen:")
        self.assertContains(antwort, reverse("verkauf:beleg", args=[self.ls2.pk]))
        self.assertNotContains(antwort, f"aus <a href=\"{reverse('verkauf:beleg', args=[self.ls1.pk])}\">")

    def test_kopf_bei_einem_lieferschein_unveraendert(self):
        ls = self.lieferschein(datum=date(2026, 3, 9))
        r = rechnung_aus_lieferscheinen([ls])
        antwort = self.client.get(reverse("verkauf:beleg", args=[r.pk]))
        self.assertNotContains(antwort, "Lieferscheinen:")
        self.assertContains(antwort, f"aus <a href=\"{reverse('verkauf:beleg', args=[ls.pk])}\">")

    def test_berechnete_lieferscheine_unter_der_rechnung(self):
        offen = self.lieferschein(datum=date(2026, 3, 9))
        zeilen = self.karte().context["zeilen"]
        belege = [z["beleg"] for z in zeilen]
        self.assertNotIn(self.ls1, belege)
        self.assertNotIn(self.ls2, belege)
        self.assertIn(offen, belege)  # noch nicht berechnet: bleibt eigene Zeile
        zeile = next(z for z in zeilen if z["beleg"] == self.r)
        self.assertEqual(zeile["lieferscheine"], [self.ls1, self.ls2])
        self.assertIsNone(zeile["bezug"])  # mehrere Lieferscheine: kein einzelner Bezug
        self.assertContains(self.karte(), "aus 2 Lieferscheinen")

    def test_filter_lieferscheine_zeigt_alle(self):
        belege = [z["beleg"] for z in self.karte(art=Belegart.LIEFERSCHEIN).context["zeilen"]]
        self.assertIn(self.ls1, belege)
        self.assertIn(self.ls2, belege)

    def test_summe_der_markierten_lieferscheine(self):
        a = self.lieferschein(datum=date(2026, 3, 9))
        self.lieferschein(datum=date(2026, 3, 10))
        antwort = self.karte()
        self.assertContains(antwort, f'value="{a.pk}" data-brutto="{a.summe_brutto}"')
        self.assertContains(antwort, "data-ls-summe")
