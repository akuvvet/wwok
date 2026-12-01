from decimal import Decimal
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from apps.finanzen.models import Zahlung
from apps.kern import kunde_loeschen as kl
from apps.kern.models import Mandant
from apps.lager.models import Bewegungsart, Lagerbewegung
from apps.shop import services
from apps.shop.models import Shop, ShopBestellung
from apps.shop.tests import FakeClient, bestellung
from apps.stammdaten.models import Ansprechpartner, Artikel, Kunde, KundeMandant, Steuersatz, Zahlungsbedingung
from apps.verkauf.models import Beleg, Belegart, Position


class KundeLoeschenTest(TestCase):
    """Auftrag des Nutzers 01.12.2026: Shop-Kunde samt Bestellung ganz löschen."""

    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        Zahlungsbedingung.objects.create(nummer=910, bezeichnung="PayPal", druck_text="PayPal")
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc",
                                        zahlungszuordnung={"PayPal": 910})
        self.win = Artikel.objects.create(nummer="WIN11", bezeichnung="Windows 11 Pro", steuersatz=st, vk1=Decimal("100"), online=True)
        services.bestellungen_abrufen(self.shop, FakeClient(self.shop, [bestellung(bezahlt=True)]))
        self.kunde = Kunde.objects.get()
        self.anderer = Kunde.objects.create(nummer="99", name1="Bleibt GmbH")

    def ausgabe(self, *args):
        out = StringIO()
        call_command("kunde_loeschen", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def test_vorschau_aendert_nichts_und_nennt_beleg(self):
        text = self.ausgabe("Max Muster")
        self.assertIn(f"Kunde {self.kunde.nummer}", text)
        self.assertIn("Bestellung", text)
        self.assertIn("VORSCHAU", text)
        self.assertTrue(Kunde.objects.filter(pk=self.kunde.pk).exists())
        self.assertEqual(Zahlung.objects.count(), 1)

    def test_loescht_kunde_bestellung_und_zahlung_shopmerker_bleibt(self):
        beleg = Beleg.objects.get()
        Lagerbewegung.objects.create(mandant=self.m, artikel=self.win, art=Bewegungsart.RETOURE, menge=Decimal("1"), beleg=beleg)
        self.ausgabe(self.kunde.nummer, "--ausfuehren", "--bestaetigung", self.kunde.nummer)
        self.assertFalse(Kunde.objects.filter(pk=self.kunde.pk).exists())
        self.assertFalse(Beleg.objects.exists())
        self.assertFalse(Position.objects.exists())
        self.assertFalse(Zahlung.objects.exists())
        self.assertFalse(Lagerbewegung.objects.exists())
        self.assertFalse(Ansprechpartner.objects.filter(kunde_id=self.kunde.pk).exists())
        self.assertFalse(KundeMandant.objects.filter(kunde_id=self.kunde.pk).exists())
        sb = ShopBestellung.objects.get()
        self.assertIsNone(sb.beleg)
        self.assertTrue(Kunde.objects.filter(pk=self.anderer.pk).exists())
        # nächster Abgleich holt die Bestellung nicht wieder
        erg = services.bestellungen_abrufen(self.shop, FakeClient(self.shop, [bestellung(bezahlt=True)]))
        self.assertEqual(erg["neu"], 0)
        self.assertFalse(Kunde.objects.filter(email="max@example.test").exists())

    def test_ohne_bestaetigung_nichts_geloescht(self):
        with self.assertRaises(CommandError):
            self.ausgabe(self.kunde.nummer, "--ausfuehren", "--bestaetigung", "falsch")
        self.assertTrue(Beleg.objects.exists())

    def test_festgeschriebene_rechnung_verhindert_loeschen(self):
        Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.kunde, nummer="RE2026-00001")
        u = kl.umfang(self.kunde)
        self.assertTrue(u["hindernisse"])
        with self.assertRaises(CommandError):
            self.ausgabe(self.kunde.nummer, "--ausfuehren", "--bestaetigung", self.kunde.nummer)
        self.assertTrue(Kunde.objects.filter(pk=self.kunde.pk).exists())
        self.assertEqual(Zahlung.objects.count(), 1)

    def test_mehrere_treffer_verlangen_nummer(self):
        Kunde.objects.create(nummer="98", name1="Max Muster Zwei")
        with self.assertRaises(CommandError):
            self.ausgabe("Muster")

    def test_verweis_anderer_daten_wird_geleert(self):
        ap = self.kunde.ansprechpartner.get()
        fremd = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=self.anderer, ansprechpartner=ap)
        kl.ausfuehren(self.kunde, self.kunde.nummer)
        fremd.refresh_from_db()
        self.assertIsNone(fremd.ansprechpartner)
