"""Wunsch des Nutzers 29.11.2026: Wie bei „Alle Belege“ zeigt ein Klick auf eine Zeile der Bestellliste unten die
Positionen der Bestellung (geteilte Ansicht, ?pos=…)."""
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Lieferant, Steuersatz

from .models import BestellPosition, BestellStatus, Bestellung


class BestellungenPositionenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.fremd = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.lf = Lieferant.objects.create(nummer="L1", name1="Techdata GmbH", kurzname="TD")
        self.maus = Artikel.objects.create(nummer="MAUS-4711", bezeichnung="Maus", steuersatz=Steuersatz.objects.get(nummer=1))
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.url = reverse("einkauf:bestellungen")

    def _bestellung(self, mandant=None, nummer="BE2026-00001", **pos):
        b = Bestellung.objects.create(mandant=mandant or self.m, lieferant=self.lf, nummer=nummer, status=BestellStatus.BESTELLT)
        BestellPosition.objects.create(bestellung=b, artikel=self.maus, bezeichnung="Funkmaus schwarz", bestellnummer="TD-99",
                                       menge=D("3"), ek=D("4.50"), **pos)
        return b

    def test_ohne_auswahl_nur_hinweis(self):
        self._bestellung()
        antwort = self.client.get(self.url)
        self.assertContains(antwort, "data-beleg=")
        self.assertContains(antwort, "hinweis-klick")
        self.assertNotContains(antwort, "Positionen zu")

    def test_angeklickte_bestellung_zeigt_positionen(self):
        b = self._bestellung(geliefert=D("1"))
        antwort = self.client.get(self.url, {"status": "offen", "pos": b.pk})
        self.assertContains(antwort, "Positionen zu")
        self.assertContains(antwort, 'title="MAUS-4711"')
        self.assertContains(antwort, "TD-99")
        self.assertContains(antwort, "Funkmaus schwarz")
        self.assertContains(antwort, "13,50")
        self.assertContains(antwort, "geliefert")  # Spalte nur, wenn schon etwas geliefert ist
        self.assertContains(antwort, 'class="belegliste geteilt"')
        self.assertContains(antwort, 'aria-selected="true"')
        self.assertContains(antwort, 'href="?status=offen" data-zu')  # „Schließen“ behält den Filter, ohne pos

    def test_fremder_mandant_wird_nicht_gezeigt(self):
        fremd = self._bestellung(mandant=self.fremd, nummer="BE2026-09999")
        antwort = self.client.get(self.url, {"pos": fremd.pk})
        self.assertNotContains(antwort, "Positionen zu")
        self.assertNotContains(antwort, "Funkmaus schwarz")

    def test_alle_belege_nutzt_denselben_baustein(self):
        antwort = self.client.get(reverse("verkauf:belege"))
        self.assertContains(antwort, "klickzeilen")
