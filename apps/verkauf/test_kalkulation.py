"""Tab „Kalkulation“ im Beleg (Wunsch des Nutzers 10.12.2026): EK, VK, Rohertrag, Marge, Nebenkosten, MwSt im Überblick."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Kunde, Steuersatz

from .models import Beleg, Belegart, Position


@override_settings(SECURE_SSL_REDIRECT=False)
class KalkulationTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.k = Kunde.objects.create(nummer="1", name1="K")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.maus = Artikel.objects.create(nummer="A1", bezeichnung="Maus", steuersatz=st, durchschnitts_ek=Decimal("40"))
        self.b = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=self.k, rabatt_prozent=Decimal("10"),
                                      versandkosten=Decimal("5.90"), verpackung=Decimal("1.10"), versicherung=Decimal("3"))
        Position.objects.create(beleg=self.b, artikel=self.maus, bezeichnung="Maus", menge=10, einzelpreis=Decimal("50"))
        self.b.berechne()

    def test_werte_und_summen_wie_im_beleg(self):
        k = self.b.kalkulation()
        z = k["zeilen"][0]
        self.assertEqual((z["nummer"], z["ek_stueck"], z["ek"], z["vk"], z["rohertrag"], z["marge"]),
                         ("A1", Decimal("40.00"), Decimal("400.00"), Decimal("500.00"), Decimal("100.00"), Decimal("20.00")))
        self.assertEqual((k["warenwert"], k["rabatt"], k["ware_netto"]), (Decimal("500.00"), Decimal("50.00"), Decimal("450.00")))
        self.assertEqual((k["rohertrag_ware"], k["marge_ware"], k["aufschlag_ware"]), (Decimal("50.00"), Decimal("11.11"), Decimal("12.50")))
        self.assertEqual(k["nebenkosten"], Decimal("10.00"))
        self.assertEqual((k["netto"], k["steuer"], k["brutto"]), (self.b.summe_netto, self.b.summe_steuer, self.b.summe_brutto))
        self.assertEqual(k["steuern"], [{"satz": Decimal("19.00"), "basis": Decimal("460.00"), "steuer": Decimal("87.40")}])
        self.assertEqual((k["rohertrag"], k["marge"], k["luecke"]), (Decimal("60.00"), Decimal("13.04"), False))

    def test_position_ohne_ek_wird_gekennzeichnet(self):
        Position.objects.create(beleg=self.b, bezeichnung="Service", menge=1, einzelpreis=Decimal("100"))
        k = self.b.kalkulation()
        self.assertTrue(k["luecke"])
        self.assertEqual((k["zeilen"][1]["ek_stueck"], k["zeilen"][1]["ek"]), (None, Decimal("0.00")))

    def test_trefferliste_sortierbar(self):
        """Artikelsuche im Beleg: Spalten Nummer, Bezeichnung, Lager und VK per Klick sortierbar (Wunsch des Nutzers 10.12.2026)."""
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        r = self.client.get(reverse("verkauf:beleg", args=[self.b.pk]))
        for spalte in ("'nummer'", "'bezeichnung'", "'lager'", "'vk'"):
            self.assertContains(r, spalte)
        self.assertContains(r, "function sortieren()")
        self.assertContains(r, "th.sortierbar")

    def test_tab_im_beleg_nur_bei_belegarten_mit_ek(self):
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        r = self.client.get(reverse("verkauf:beleg", args=[self.b.pk]))
        self.assertContains(r, 'data-tab="kalkulation"')
        self.assertContains(r, 'id="tab-kalkulation"')
        self.assertContains(r, "Rohertrag gesamt")
        self.assertContains(r, "Aufschlag auf EK")
        ls = Beleg.objects.create(mandant=self.m, art=Belegart.LIEFERSCHEIN, kunde=self.k)
        self.assertIsNone(ls.kalkulation())
        r = self.client.get(reverse("verkauf:beleg", args=[ls.pk]))
        self.assertNotContains(r, 'data-tab="kalkulation"')
