"""Befehl shop_altbestand_abschliessen: Vorschau, Ausführen ohne Mails, Eingrenzung. Der Shop ist immer ersetzt."""
from datetime import date
from io import StringIO
from unittest import mock

from django.core.management import CommandError, call_command
from django.test import TestCase

from apps.kern.models import Mandant

from .models import Shop
from .shopware import ShopFehler, ShopwareClient


def b(nr, status, zahlung="open", lieferung="open", tag="2026-12-01"):
    def z(name):
        return {"technicalName": name}
    return {"id": f"o{nr}", "orderNumber": str(nr), "orderDateTime": f"{tag}T10:00:00.000+00:00", "amountTotal": 10, "stateMachineState": z(status),
            "transactions": [{"id": f"t{nr}", "stateMachineState": z(zahlung)}], "deliveries": [{"id": f"d{nr}", "stateMachineState": z(lieferung)}]}


class AltbestandTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        self.daten = [b(1, "open", "paid"), b(2, "in_progress"), b(3, "completed", "paid"), b(4, "cancelled", "paid"),
                      b(5, "completed", "paid", "returned"), b(6, "open", tag="2026-12-28")]

    def lauf(self, fehler=None, **opts):
        aus, self.aufrufe = StringIO(), []

        def api(client, methode, pfad, daten=None, kopf=None):
            if pfad == "/api/search/order":
                return {"data": self.daten}
            if fehler and fehler in pfad:
                raise ShopFehler("Shop antwortet mit 400")
            self.aufrufe.append((pfad.replace("/api/_action/", ""), daten))
            return {}
        with mock.patch.object(ShopwareClient, "api", api):
            call_command("shop_altbestand_abschliessen", stdout=aus, stderr=aus, **opts)
        return aus.getvalue()

    def test_vorschau_aendert_nichts(self):
        text = self.lauf()
        self.assertEqual(self.aufrufe, [])
        self.assertIn("4 Bestellungen, 3 auf „Abgeschlossen“, 2 auf „Versandt“; 4 davon", text)
        self.assertIn("nicht in WaWOK", text)
        self.assertIn("Nur Vorschau", text)

    def test_ausfuehren_ohne_mails(self):
        self.lauf(ausfuehren=True)
        ohne = {"sendMail": False}
        self.assertEqual(self.aufrufe, [
            ("order_delivery/d1/state/ship", ohne), ("order/o1/state/process", ohne), ("order/o1/state/complete", ohne),
            ("order/o2/state/complete", ohne), ("order_delivery/d3/state/ship", ohne),
            ("order/o6/state/process", ohne), ("order/o6/state/complete", ohne)])

    def test_eingrenzen(self):
        self.assertNotIn("2026-12-28", self.lauf(bis=date(2026, 12, 15)))
        self.assertIn(": 0 Bestellungen", self.lauf(nur_berechnete=True))

    def test_fehler_haelt_die_anderen_nicht_auf(self):
        text = self.lauf(fehler="/order/o1/", ausfuehren=True)
        self.assertIn("1: Shop antwortet mit 400", text)
        self.assertIn("3 Bestellungen geändert, 1 Fehler", text)

    def test_mehrere_shops_muessen_gewaehlt_werden(self):
        Shop.objects.create(mandant=self.m, name="Zweiter", url="https://zwei.example.test", client_id="x")
        with self.assertRaisesMessage(CommandError, "--shop"):
            self.lauf()
        self.assertIn("Webshop: 4", self.lauf(shop=self.shop.pk))
