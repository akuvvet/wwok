"""Artikel-Dubletten (03.12.2026): Warnung in der Artikelmaske und Dublettenliste (apps/stammdaten/dubletten.py)."""
from django.urls import reverse

from . import dubletten
from .models import Artikel, Hersteller
from .test_entscheidungen_c import BasisTest


class DublettenTest(BasisTest):
    def setUp(self):
        super().setUp()
        self.giga = Hersteller.objects.create(name="Gigabyte")
        self.asus = Hersteller.objects.create(name="ASUS")
        self.alt = Artikel.objects.create(nummer="23903", bezeichnung="RTX 3060 Gaming OC", steuersatz=self.st, hersteller=self.giga,
                                          herstellernummer="GV-N3060WF2OC-12GD 2.0", ean="4719331312862")

    def daten(self, **extra):
        d = {"nummer": "24152", "typ": "A", "bezeichnung": "RTX 3060 Windforce", "mengeneinheit": "Stück", "steuersatz": self.st.pk,
             "vk1": "10.00", "md-lagerplatz": "", "md-mindestbestand": "0", "md-maximalbestand": "0"}
        d.update(extra)
        return d

    # --- Warnung beim Speichern ---
    def test_gleiche_herstellernummer_und_hersteller_warnt(self):
        r = self.client.post(reverse("stammdaten:artikel_neu"),
                             self.daten(herstellernummer=" gv-n3060wf2oc-12gd 2.0 ", hersteller=self.giga.pk))
        self.assertEqual(r.status_code, 422)
        self.assertContains(r, "Herstellernummer", status_code=422)
        self.assertContains(r, "23903", status_code=422)
        self.assertContains(r, "Trotzdem speichern", status_code=422)
        self.assertFalse(Artikel.objects.filter(nummer="24152").exists())
        r = self.client.post(reverse("stammdaten:artikel_neu"),
                             self.daten(herstellernummer="GV-N3060WF2OC-12GD 2.0", hersteller=self.giga.pk, trotzdem="1"))
        self.assertEqual(r.status_code, 200)
        self.assertTrue(Artikel.objects.filter(nummer="24152").exists())

    def test_gleiche_herstellernummer_anderer_hersteller_ohne_ean_warnt_nicht(self):
        r = self.client.post(reverse("stammdaten:artikel_neu"), self.daten(herstellernummer="GV-N3060WF2OC-12GD 2.0", hersteller=self.asus.pk))
        self.assertEqual(r.status_code, 200)

    def test_herstellernummer_mit_gleicher_ean_warnt_auch_ohne_hersteller(self):
        r = self.client.post(reverse("stammdaten:artikel_neu"), self.daten(herstellernummer="GV-N3060WF2OC-12GD 2.0", ean="4719331312862"))
        self.assertContains(r, "Die EAN 4719331312862 gibt es schon", status_code=422)

    def test_bearbeiten_ohne_aenderung_der_kennungen_warnt_nicht(self):
        zweit = Artikel.objects.create(nummer="24152", bezeichnung="RTX", steuersatz=self.st, hersteller=self.giga,
                                       herstellernummer="GV-N3060WF2OC-12GD 2.0")
        r = self.client.post(reverse("stammdaten:artikel_bearbeiten", args=[zweit.pk]),
                             self.daten(bezeichnung="RTX neu", herstellernummer="GV-N3060WF2OC-12GD 2.0", hersteller=self.giga.pk))
        self.assertEqual(r.status_code, 200, r.content[:300])  # bestehende Dublette: Bezeichnung ändern geht ohne Rückfrage
        r = self.client.post(reverse("stammdaten:artikel_bearbeiten", args=[zweit.pk]),
                             self.daten(bezeichnung="RTX neu", herstellernummer="GV-N3060WF2OC-12GD 2.0", hersteller=self.giga.pk,
                                        ean="4719331312862"))
        self.assertContains(r, "23903", status_code=422)  # EAN geändert: jetzt wird geprüft

    # --- Liste ---
    def test_gruppen(self):
        b = Artikel.objects.create(nummer="24152", bezeichnung="RTX", steuersatz=self.st, hersteller=self.giga,
                                   herstellernummer="gv-n3060wf2oc-12gd 2.0 ")
        Artikel.objects.create(nummer="5000", bezeichnung="andere Firma", steuersatz=self.st, hersteller=self.asus,
                               herstellernummer="GV-N3060WF2OC-12GD 2.0")  # gleiche Nummer, anderer Hersteller, keine EAN
        c = Artikel.objects.create(nummer="6000", bezeichnung="Kabel", steuersatz=self.st, ean="111")
        d = Artikel.objects.create(nummer="6001", bezeichnung="Kabel 2", steuersatz=self.st, ean="111")
        g = dubletten.gruppen()
        self.assertEqual([[a.pk for a in x] for x in g], [[self.alt.pk, b.pk], [c.pk, d.pk]])
        self.assertEqual(dubletten.anzahl(), 2)

    def test_liste_und_knopf(self):
        self.assertNotContains(self.client.get(reverse("lager:uebersicht")), "Dubletten (")
        Artikel.objects.create(nummer="24152", bezeichnung="RTX Windforce", steuersatz=self.st, ean="4719331312862")
        self.assertContains(self.client.get(reverse("lager:uebersicht")), "Dubletten (1)")
        r = self.client.get(reverse("stammdaten:dubletten"))
        self.assertContains(r, "Artikel-Dubletten (1)")
        self.assertContains(r, "RTX Windforce")
        self.assertContains(r, "bekommt Preise")
        self.assertContains(r, "artikel_loeschen")
