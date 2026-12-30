"""Nach dem Import setzt WaWOK die Bestellung im Shop von „Offen“ auf „In Bearbeitung“ (Wunsch des Nutzers 11.12.2026)."""
from decimal import Decimal

from django.test import TestCase

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Steuersatz

from . import services
from .models import Shop, ShopBestellung, SyncProtokoll
from .shopware import ShopFehler
from .tests import FakeClient, bestellung
from apps.verkauf import uebernahme
from apps.verkauf.models import Beleg, Belegart


def mit_status(b, status):
    b["stateMachineState"] = {"technicalName": status}
    return b


class BestellstatusTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        Artikel.objects.create(nummer="WIN11", bezeichnung="Windows 11 Pro", typ="L", steuersatz=st, vk1=Decimal("100"), online=True)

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


class AbschlussTest(BestellstatusTest):
    """Ist die Shop-Bestellung in WaWOK zur Rechnung geworden (abgeschlossen, nichts mehr offen), wird sie im Shop „Abgeschlossen“."""

    def importieren(self, status="open"):
        self.b = mit_status(bestellung(), status)
        self.c = FakeClient(self.shop, [self.b])
        services.bestellungen_abrufen(self.shop, self.c)
        self.b["stateMachineState"]["technicalName"] = "in_progress"  # der Shop steht danach auf „In Bearbeitung“
        self.c.statuswechsel = []
        return ShopBestellung.objects.get().beleg

    def rechnung(self, ab, mengen=None, abschliessen=True):
        re = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=ab.kunde, vorgaenger=ab)
        re.uebernahmen_neu = uebernahme.menge_verschieben(ab, re, mengen or {p.pk: p.menge for p in ab.positionen.all()})
        re.berechne()
        if abschliessen:
            re.abschliessen()
        return re

    def test_rechnung_setzt_bestellung_im_shop_abgeschlossen(self):
        self.rechnung(self.importieren())
        erg = services.bestellungen_abrufen(self.shop, self.c)
        self.assertEqual(self.c.statuswechsel, [("o1", "complete")])
        self.assertEqual(erg["abgeschlossen"], 1)
        self.assertTrue(ShopBestellung.objects.get().abschluss_gemeldet)
        self.assertIn("Abgeschlossen", SyncProtokoll.objects.latest("pk").meldung)
        services.bestellungen_abrufen(self.shop, self.c)  # nur einmal
        self.assertEqual(self.c.statuswechsel, [("o1", "complete")])

    def test_ohne_rechnung_oder_mit_entwurf_bleibt_der_shopstatus(self):
        ab = self.importieren()
        services.bestellungen_abrufen(self.shop, self.c)
        self.rechnung(ab, abschliessen=False)  # Rechnung noch nicht abgeschlossen
        services.bestellungen_abrufen(self.shop, self.c)
        self.assertEqual(self.c.statuswechsel, [])
        self.assertFalse(ShopBestellung.objects.get().abschluss_gemeldet)

    def test_teilrechnung_meldet_noch_nicht(self):
        ab = self.importieren()
        pos = ab.positionen.filter(menge__gt=1).first()
        self.rechnung(ab, {pos.pk: Decimal("1")})
        services.bestellungen_abrufen(self.shop, self.c)
        self.assertEqual(self.c.statuswechsel, [])

    def test_noch_offene_shopbestellung_wird_erst_in_bearbeitung_dann_abgeschlossen(self):
        ab = self.importieren()
        self.b["stateMachineState"]["technicalName"] = "open"
        self.rechnung(ab)
        services.bestellungen_abrufen(self.shop, self.c)
        self.assertEqual(self.c.statuswechsel, [("o1", "process"), ("o1", "complete")])

    def test_im_shop_storniert_wird_nicht_abgeschlossen(self):
        ab = self.importieren()
        self.rechnung(ab)
        self.b["stateMachineState"]["technicalName"] = "cancelled"
        services.bestellungen_abrufen(self.shop, self.c)
        self.assertEqual(self.c.statuswechsel, [])
