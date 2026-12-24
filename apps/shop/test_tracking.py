"""Sendungsnummer an die Shop-Bestellung zurückmelden (trackingCodes an der order_delivery). Der Shop ist immer ersetzt."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde
from apps.verkauf.models import Beleg, Belegart, Versand

from .models import Shop, ShopBestellung, SyncProtokoll
from .shopware import ShopFehler, ShopwareClient
from .tracking import shop_ids, shopbestellung_zu, tracking_melden


class Client(ShopwareClient):
    def __init__(self, shop, lieferungen=None, haupt=None, fehler=None):
        super().__init__(shop)
        self.lieferungen = [{"id": "d1", "trackingCodes": []}] if lieferungen is None else lieferungen
        self.haupt, self.fehler, self.aufrufe = haupt, fehler, []

    def bestellungen(self, seit=None, seite=1, limit=50, ids=None):
        return {"data": [{"id": ids[0], "primaryOrderDeliveryId": self.haupt, "deliveries": self.lieferungen}]}

    def api(self, methode, pfad, daten=None, kopf=None):
        if self.fehler:
            raise self.fehler
        self.aufrufe.append((methode, pfad, daten))
        return {}


class TrackingTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.kunde = Kunde.objects.create(nummer="1", name1="Muster")
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        self.ab = self.beleg(Belegart.AUFTRAG)
        ShopBestellung.objects.create(shop=self.shop, shop_id_extern="o1", bestellnummer="10001", beleg=self.ab)
        self.ls = self.beleg(Belegart.LIEFERSCHEIN, vorgaenger=self.ab)
        self.v = Versand.objects.create(beleg=self.ls, sendungsnummer="00340001")

    def beleg(self, art, **felder):
        return Beleg.objects.create(mandant=self.m, art=art, kunde=self.kunde, **felder)

    def test_nummer_an_die_lieferung(self):
        c = Client(self.shop)
        ok, text = tracking_melden(self.v, c)
        self.assertTrue(ok, text)
        self.assertEqual(c.aufrufe, [("PATCH", "/api/order-delivery/d1", {"trackingCodes": ["00340001"]})])
        self.assertTrue(SyncProtokoll.objects.get(art="versand").erfolgreich)

    def test_vorhandene_nummern_bleiben_und_nichts_doppelt(self):
        c = Client(self.shop, [{"id": "d1", "trackingCodes": ["ALT"]}])
        tracking_melden(self.v, c)
        self.assertEqual(c.aufrufe[0][2], {"trackingCodes": ["ALT", "00340001"]})
        c = Client(self.shop, [{"id": "d1", "trackingCodes": ["00340001"]}])
        self.assertTrue(tracking_melden(self.v, c)[0])
        self.assertEqual(c.aufrufe, [])

    def test_entfernen_nach_storno(self):
        c = Client(self.shop, [{"id": "d1", "trackingCodes": ["ALT", "00340001"]}])
        tracking_melden(self.v, c, entfernen=True)
        self.assertEqual(c.aufrufe[0][2], {"trackingCodes": ["ALT"]})

    def test_hauptlieferung_bzw_hoechste_versandkosten(self):
        lieferungen = [{"id": "rabatt", "shippingCosts": {"totalPrice": -5}}, {"id": "paket", "shippingCosts": {"totalPrice": 5}}]
        self.assertEqual(Client(self.shop, lieferungen).lieferung_zur_bestellung("o1"), ("paket", []))
        self.assertEqual(Client(self.shop, lieferungen, haupt="rabatt").lieferung_zur_bestellung("o1")[0], "rabatt")

    def test_fehler_wird_nur_protokolliert(self):
        ok, text = tracking_melden(self.v, Client(self.shop, fehler=ShopFehler("Shop antwortet mit 500")))
        self.assertFalse(ok)
        self.assertIn("500", text)
        self.assertFalse(SyncProtokoll.objects.get(art="versand").erfolgreich)
        self.assertFalse(tracking_melden(self.v, Client(self.shop, lieferungen=[]))[0])

    def test_shop_ids_gesammelt_wie_einzeln(self):
        re = self.beleg(Belegart.RECHNUNG)
        re.lieferscheine.add(self.ls)  # Sammelrechnung: über den Lieferschein zur Bestellung
        fremd = Beleg.objects.create(mandant=self.m, art=Belegart.LIEFERSCHEIN, vorgaenger=self.ab,
                                     kunde=Kunde.objects.create(nummer="2", name1="Anderer"))  # Kopie für jemand anderen
        sendungen = [self.v, Versand.objects.create(beleg=re, sendungsnummer="2"),
                     Versand.objects.create(beleg=fremd, sendungsnummer="3"),
                     Versand.objects.create(beleg=self.beleg(Belegart.LIEFERSCHEIN), sendungsnummer="4")]
        erwartet = {v.pk for v in sendungen if shopbestellung_zu(v.beleg) is not None}
        self.assertEqual(erwartet, {sendungen[0].pk, sendungen[1].pk})
        with self.assertNumQueries(3):  # zwei Vorgängerstufen und die Bestellungen, unabhängig von der Zahl der Sendungen
            self.assertEqual(shop_ids(sendungen), erwartet)

    def test_nur_belege_aus_dem_shop(self):
        andere = Versand.objects.create(beleg=self.beleg(Belegart.LIEFERSCHEIN), sendungsnummer="1")
        with mock.patch("apps.shop.tracking.ShopwareClient") as client:
            self.assertIsNone(tracking_melden(andere))
            self.assertIsNone(tracking_melden(Versand.objects.create(beleg=self.ls)))  # ohne Sendungsnummer
        client.assert_not_called()

    def test_kette_ueber_rechnung_und_anderer_kunde(self):
        re = self.beleg(Belegart.RECHNUNG, vorgaenger=self.ls)
        self.assertEqual(shopbestellung_zu(re).bestellnummer, "10001")
        fremd = Beleg.objects.create(mandant=self.m, art=Belegart.LIEFERSCHEIN, vorgaenger=self.ab,
                                     kunde=Kunde.objects.create(nummer="2", name1="Anderer"))
        self.assertIsNone(shopbestellung_zu(fremd))

    def test_einzelversand_meldet_und_ein_fehler_blockiert_nicht(self):
        self.client.force_login(get_user_model().objects.create_user("u", password="x"))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.v.delete()
        with mock.patch("apps.shop.tracking.ShopwareClient") as client:
            client.return_value.lieferung_zur_bestellung.side_effect = ShopFehler("Shop nicht erreichbar")
            antwort = self.client.post(reverse("verkauf:beleg_versand", args=[self.ls.pk]),
                                       {"aktion": "neu", "sendungsnummer": "JJD 1", "produkt": "paket"}, follow=True)
        self.assertEqual(self.ls.versendungen.get().sendungsnummer, "JJD1")
        self.assertContains(antwort, "nicht gemeldet")
