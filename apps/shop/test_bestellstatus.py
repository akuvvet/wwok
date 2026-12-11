"""Nach dem Import setzt wwok die Bestellung im Shop von „Offen“ auf „In Bearbeitung“ (Wunsch des Nutzers 11.12.2026)."""
from decimal import Decimal

from django.test import TestCase

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Steuersatz

from . import services
from .models import Shop, ShopBestellung, SyncProtokoll
from .shopware import ShopFehler
from .tests import FakeClient, bestellung


def mit_status(b, status):
    b["stateMachineState"] = {"technicalName": status}
    return b


class BestellstatusTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        Artikel.objects.create(nummer="WIN11", bezeichnung="Windows 11 Pro", steuersatz=st, vk1=Decimal("100"), online=True)

    def test_neue_bestellung_wird_im_shop_in_bearbeitung_gesetzt(self):
        c = FakeClient(self.shop, [mit_status(bestellung(), "open")])
        erg = services.bestellungen_abrufen(self.shop, c)
        self.assertEqual((erg["neu"], erg["in_bearbeitung"]), (1, 1))
        self.assertEqual(c.statuswechsel, [("o1", "process")])
        self.assertTrue(ShopBestellung.objects.get().status_gemeldet)
        self.assertIn("In Bearbeitung", SyncProtokoll.objects.latest("pk").meldung)
        services.bestellungen_abrufen(self.shop, c)  # zweiter Abruf: nicht noch einmal
        self.assertEqual(c.statuswechsel, [("o1", "process")])

    def test_anderer_status_im_shop_bleibt_unveraendert(self):
        c = FakeClient(self.shop, [mit_status(bestellung(), "completed")])
        services.bestellungen_abrufen(self.shop, c)
        self.assertFalse(getattr(c, "statuswechsel", []))
        self.assertTrue(ShopBestellung.objects.get().status_gemeldet)

    def test_fehler_beim_setzen_wird_beim_naechsten_abruf_wiederholt(self):
        c = FakeClient(self.shop, [mit_status(bestellung(), "open")])
        c.status_fehler = ShopFehler("Shop antwortet mit 500")
        erg = services.bestellungen_abrufen(self.shop, c)
        self.assertEqual(erg["neu"], 1)  # der Import selbst klappt
        self.assertIn("In Bearbeitung setzen", erg["statusfehler"])
        self.assertFalse(ShopBestellung.objects.get().status_gemeldet)
        c.status_fehler = None
        services.bestellungen_abrufen(self.shop, c)
        self.assertEqual(c.statuswechsel, [("o1", "process")])
        self.assertTrue(ShopBestellung.objects.get().status_gemeldet)
