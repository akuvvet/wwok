"""Zahlung und Lieferung im Shop nachziehen: „Bezahlt“ bei Zahlung in WaWOK, „Versandt“ nach Druck/Mail der Rechnung."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.finanzen import services as fin
from apps.finanzen.models import Zahlung
from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Steuersatz
from apps.verkauf import uebernahme
from apps.verkauf.mail import MailFehler
from apps.verkauf.models import Beleg, Belegart, Versand

from . import services
from .models import RechnungAusgabe, Shop, ShopBestellung, SyncProtokoll
from .shopware import ShopFehler, ShopwareClient, zahlung_der_bestellung
from .status import rechnung_ausgegeben
from .tests import FakeClient, bestellung
from .tracking import tracking_melden


class StatusClient(FakeClient):
    """Merkt sich Zahlungs-, Liefer- und Sendungsnummernaufrufe und ändert den Stand wie der Shop."""
    fehler = None

    def __init__(self, shop, b):
        super().__init__(shop, [b])
        self.b, self.aufrufe = b, []

    def bestellungen(self, seit=None, seite=1, limit=50, ids=None):
        return {"data": [self.b] if ids is None or self.b["id"] in ids else []}

    def bestellstatus_setzen(self, bestell_id, aktion):
        self.b["stateMachineState"] = {"technicalName": {"process": "in_progress", "complete": "completed"}[aktion]}

    def zahlungsstatus_setzen(self, zahlung_id, aktion, mail=True):
        if self.fehler:
            raise self.fehler
        self.aufrufe.append((zahlung_id, aktion, mail))
        next(t for t in self.b["transactions"] if t["id"] == zahlung_id)["stateMachineState"] = {
            "technicalName": "open" if aktion == "reopen" else aktion}

    def lieferstatus_setzen(self, lieferung_id, aktion, mail=True):
        if self.fehler:
            raise self.fehler
        self.aufrufe.append((lieferung_id, aktion) if mail else (lieferung_id, aktion, "ohne Mail"))
        self.b["deliveries"][0]["stateMachineState"] = {"technicalName": "shipped"}

    def sendungsnummern_setzen(self, lieferung_id, codes):
        self.aufrufe.append((lieferung_id, codes))
        self.b["deliveries"][0]["trackingCodes"] = codes


class Basis(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        Artikel.objects.create(nummer="WIN11", bezeichnung="Windows 11 Pro", typ="L", steuersatz=st, vk1=Decimal("100"), online=True)
        b = bestellung()
        b["stateMachineState"] = {"technicalName": "open"}
        b["transactions"][0]["id"] = "t1"
        b["deliveries"][0].update(id="d1", trackingCodes=[], stateMachineState={"technicalName": "open"})
        self.c = StatusClient(self.shop, b)
        self.abruf()
        self.ab = self.sb.beleg
        self.c.b["amountTotal"] = float(self.ab.summe_brutto)

    @property
    def sb(self):
        return ShopBestellung.objects.get()

    def abruf(self):
        return services.bestellungen_abrufen(self.shop, self.c)

    def rechnung(self, mengen=None):
        re = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.ab.kunde, vorgaenger=self.ab)
        re.uebernahmen_neu = uebernahme.menge_verschieben(self.ab, re, mengen or {p.pk: p.menge for p in self.ab.positionen.all()})
        re.berechne()
        re.abschliessen()
        re.refresh_from_db()
        return re

    def zahlen(self, beleg, betrag=None):
        return fin.zahlung_buchen(beleg, betrag or beleg.summe_brutto, timezone.localdate(), "bank", "Überweisung")


class BezahltTest(Basis):
    def test_ohne_zahlung_bleibt_offen(self):
        self.rechnung()
        self.abruf()
        self.assertEqual(self.c.aufrufe, [])

    def test_zahlung_auf_die_rechnung(self):
        re = self.rechnung()
        self.zahlen(re, Decimal("10"))
        self.abruf()
        self.assertEqual(self.c.aufrufe, [])  # Teilzahlung
        self.zahlen(re, fin.offen(re))
        self.assertEqual(self.abruf()["bezahlt"], 1)
        self.assertEqual(self.c.aufrufe, [("t1", "paid", True)])
        self.assertIn("Bezahlt", SyncProtokoll.objects.latest("pk").meldung)
        self.abruf()
        self.assertEqual(len(self.c.aufrufe), 1)  # nur einmal
        self.assertNotIn("nicht gebucht", self.sb.hinweis)  # der eigene Status kommt nicht als Shop-Zahlung zurück
        self.assertFalse(self.sb.zahlung_gebucht)

    def test_vorkasse_auf_die_bestellung(self):
        self.zahlen(self.ab)
        self.abruf()
        self.assertEqual(self.c.aufrufe, [("t1", "paid", True)])

    def test_nur_gutgeschrieben_oder_zurueckgezahlt_ist_nicht_bezahlt(self):
        z = self.zahlen(self.ab)
        Zahlung.objects.create(mandant=self.m, beleg=self.ab, betrag=-z.betrag, datum=z.datum, zahlart=z.zahlart)
        self.abruf()
        self.assertEqual(self.c.aufrufe, [])

    def test_alte_zahlung_ohne_mail_an_den_kunden(self):
        z = self.zahlen(self.ab)
        Zahlung.objects.filter(pk=z.pk).update(erfasst_am=timezone.now() - timedelta(days=10))
        self.abruf()
        self.assertEqual(self.c.aufrufe, [("t1", "paid", False)])

    def test_abgebrochene_zahlung_wird_erst_geoeffnet(self):
        self.c.b["transactions"][0]["stateMachineState"] = {"technicalName": "cancelled"}
        self.zahlen(self.ab)
        self.abruf()
        self.assertEqual([a[1] for a in self.c.aufrufe], ["reopen", "paid"])

    def test_erstattet_oder_storniert_bleibt(self):
        self.zahlen(self.ab)
        self.c.b["stateMachineState"] = {"technicalName": "cancelled"}
        self.abruf()
        self.assertEqual(self.c.aufrufe, [])
        ShopBestellung.objects.update(im_shop_storniert_am=None)
        self.c.b["stateMachineState"] = {"technicalName": "completed"}
        self.c.b["transactions"][0]["stateMachineState"] = {"technicalName": "refunded"}
        self.abruf()
        self.assertEqual(self.c.aufrufe, [])

    def test_fehler_wird_wiederholt(self):
        self.zahlen(self.ab)
        self.c.fehler = ShopFehler("Shop antwortet mit 500")
        self.assertIn("500", self.abruf()["statusfehler"])
        self.assertFalse(self.sb.zahlung_gemeldet)
        self.c.fehler = None
        self.abruf()
        self.assertTrue(self.sb.zahlung_gemeldet)


    def test_anzahlung_und_teilrechnung_ist_nicht_bezahlt(self):
        gesamt = self.ab.summe_brutto
        self.zahlen(self.ab, Decimal("119"))
        pos = self.ab.positionen.filter(menge__gt=1).first()
        self.rechnung({pos.pk: Decimal("1")})
        self.ab.refresh_from_db()
        self.assertLessEqual(self.ab.summe_brutto, Decimal("119.01"))  # die Bestellung führt nur noch den Rest
        self.abruf()
        self.assertEqual(self.c.aufrufe, [])
        self.zahlen(self.ab, gesamt - Decimal("119"))
        self.abruf()
        self.assertEqual(self.c.aufrufe, [("t1", "paid", True)])

    def test_bezahlte_proforma(self):
        pf = self.ab.kopieren_als(Belegart.PROFORMA)
        if not pf.abgeschlossen:
            pf.abschliessen()
        pf.refresh_from_db()
        self.abruf()
        self.assertEqual(self.c.aufrufe, [])
        self.zahlen(pf)
        self.abruf()
        self.assertEqual(self.c.aufrufe, [("t1", "paid", True)])


class VersandtTest(Basis):
    def test_rest_im_entwurf_oder_lieferschein_haelt_alles_auf(self):
        a, b = list(self.ab.positionen.all())[:2]
        self.c.b["amountTotal"] = 999  # der Rest ist hier nur ein Gutschein: Der Eingang soll die Shop-Summe nicht erreichen
        re = self.rechnung({a.pk: a.menge})
        rechnung_ausgegeben(re)
        self.zahlen(re, fin.offen(re))
        rest = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.ab.kunde, vorgaenger=self.ab)
        uebernahme.menge_verschieben(self.ab, rest, {b.pk: b.menge})
        for art in (Belegart.RECHNUNG, Belegart.LIEFERSCHEIN):
            Beleg.objects.filter(pk=rest.pk).update(art=art)
            self.abruf()
            self.assertEqual(self.c.aufrufe, [], art)
            self.assertFalse(self.sb.abschluss_gemeldet)

    def test_nachdruck_einer_alten_rechnung_ohne_mails(self):
        re = self.rechnung()
        alt = timezone.now() - timedelta(days=90)
        Beleg.objects.filter(pk=re.pk).update(abgeschlossen_am=alt)
        rechnung_ausgegeben(re)
        self.abruf()
        self.assertEqual(self.c.aufrufe, [("d1", "ship", "ohne Mail")])
        self.assertEqual(self.sb.versand_gemeldet_am, alt)  # zu alt für die Bitte um Bewertung

    def test_erst_nach_dem_druck(self):
        re = self.rechnung()
        self.abruf()
        self.assertEqual(self.c.aufrufe, [])
        rechnung_ausgegeben(re)
        rechnung_ausgegeben(re)
        self.assertEqual(RechnungAusgabe.objects.count(), 1)
        self.assertEqual(self.abruf()["versandt"], 1)
        self.assertEqual(self.c.aufrufe, [("d1", "ship")])
        self.abruf()
        self.assertEqual(len(self.c.aufrufe), 1)

    def test_umgewandelte_bestellung(self):
        Beleg.objects.filter(pk=self.ab.pk).update(art=Belegart.RECHNUNG, nummer="RE-1", abgeschlossen=True,
                                                    abgeschlossen_am=timezone.now())
        self.ab.refresh_from_db()
        rechnung_ausgegeben(self.ab)
        self.zahlen(self.ab)
        self.abruf()
        self.assertEqual(self.c.aufrufe, [("t1", "paid", True), ("d1", "ship")])

    def test_teilrechnung_meldet_noch_nicht(self):
        pos = self.ab.positionen.filter(menge__gt=1).first()
        rechnung_ausgegeben(self.rechnung({pos.pk: Decimal("1")}))
        self.abruf()
        self.assertEqual(self.c.aufrufe, [])

    def test_nummer_geht_vor_dem_status_hinaus(self):
        re = self.rechnung()
        Versand.objects.create(beleg=re, sendungsnummer="0034")
        rechnung_ausgegeben(re)
        self.abruf()
        self.assertEqual(self.c.aufrufe, [("d1", ["0034"]), ("d1", "ship")])

    def test_gescheiterte_nummer_wird_nachgeholt(self):
        v = Versand.objects.create(beleg=self.rechnung(), sendungsnummer="0034")
        with mock.patch.object(self.c, "lieferung_zur_bestellung", side_effect=ShopFehler("weg")):
            self.assertFalse(tracking_melden(v, self.c)[0])
        self.assertTrue(self.sb.tracking_offen)
        self.abruf()
        self.assertEqual(self.c.aufrufe, [("d1", ["0034"])])  # ohne Druck kein „Versandt“
        self.assertFalse(self.sb.tracking_offen)

    def test_druck_sammeldruck_und_mail_werden_vermerkt(self):
        re = self.rechnung()
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.assertContains(self.client.get(reverse("verkauf:beleg_ansicht", args=[re.pk])), reverse("verkauf:beleg_gedruckt", args=[re.pk]))
        self.client.get(reverse("verkauf:beleg_pdf", args=[re.pk]))
        self.assertFalse(RechnungAusgabe.objects.exists())  # nur angesehen
        self.assertEqual(self.client.get(reverse("verkauf:beleg_gedruckt", args=[re.pk])).status_code, 405)
        self.assertEqual(self.client.post(reverse("verkauf:beleg_gedruckt", args=[re.pk])).status_code, 204)
        self.assertEqual(RechnungAusgabe.objects.get().beleg, re)
        RechnungAusgabe.objects.all().delete()
        self.assertEqual(self.client.post(reverse("verkauf:belege_drucken"), {"auswahl": [re.pk]})["Content-Type"], "application/pdf")
        self.assertTrue(RechnungAusgabe.objects.exists())
        RechnungAusgabe.objects.all().delete()
        from apps.verkauf.mail import beleg_senden
        with mock.patch("apps.verkauf.mail.senden", return_value=mock.Mock()):
            beleg_senden(re, "k@example.test", "Rechnung", "Text")
        self.assertTrue(RechnungAusgabe.objects.exists())

    def test_andere_rechnungen_werden_nicht_vermerkt(self):
        ohne = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.ab.kunde, nummer="RE-9", abgeschlossen=True)
        rechnung_ausgegeben(ohne)
        rechnung_ausgegeben(self.ab)
        self.assertFalse(RechnungAusgabe.objects.exists())


class BewertungTest(Basis):
    def setUp(self):
        super().setUp()
        Shop.objects.update(bewertung_link="https://bewerten.example.test/x", bewertung_tage=0)
        self.shop.refresh_from_db()
        patch = mock.patch("apps.shop.bewertung.senden_an")
        self.senden = patch.start()
        self.addCleanup(patch.stop)

    def erledigen(self):
        re = self.rechnung()
        rechnung_ausgegeben(re)
        self.zahlen(re)
        return re

    def test_einmal_wenn_alles_erledigt_ist(self):
        re = self.rechnung()
        rechnung_ausgegeben(re)
        self.abruf()
        self.senden.assert_not_called()  # noch nicht bezahlt
        self.zahlen(re)
        self.assertEqual(self.abruf()["bewertungen"], 1)
        mandant, an, betreff, text = self.senden.call_args.args
        self.assertEqual((mandant, an), (self.m, "max@example.test"))
        self.assertIn("10001", betreff)
        self.assertIn("https://bewerten.example.test/x", text)
        self.assertNotIn("{", betreff + text)
        self.abruf()
        self.assertEqual(self.senden.call_count, 1)

    def test_ohne_link_keine_mail(self):
        self.shop.bewertung_link = ""
        self.erledigen()
        self.abruf()
        self.senden.assert_not_called()

    def test_wartezeit_und_nachfrist(self):
        self.shop.bewertung_tage = 7
        self.erledigen()
        self.abruf()
        self.senden.assert_not_called()
        ShopBestellung.objects.update(versand_gemeldet_am=timezone.now() - timedelta(days=60))  # Link erst viel später eingetragen
        self.abruf()
        self.senden.assert_not_called()
        ShopBestellung.objects.update(versand_gemeldet_am=timezone.now() - timedelta(days=8))
        self.abruf()
        self.senden.assert_called_once()

    def test_retoure_erstattung_oder_gutschrift_keine_mail(self):
        self.shop.bewertung_tage = 1
        re = self.erledigen()
        self.abruf()
        ShopBestellung.objects.update(versand_gemeldet_am=timezone.now() - timedelta(days=2))
        self.c.b["transactions"][0]["stateMachineState"] = {"technicalName": "refunded"}
        self.abruf()
        self.c.b["transactions"][0]["stateMachineState"] = {"technicalName": "paid"}
        self.c.b["deliveries"][0]["stateMachineState"] = {"technicalName": "returned"}
        self.abruf()
        self.c.b["deliveries"][0]["stateMachineState"] = {"technicalName": "shipped"}
        Beleg.objects.create(mandant=self.m, art=Belegart.GUTSCHRIFT, kunde=re.kunde, vorgaenger=re)
        self.abruf()
        self.senden.assert_not_called()

    def test_mailfehler_hoechstens_drei_versuche(self):
        self.senden.side_effect = MailFehler("SMTP weg")
        self.erledigen()
        self.assertIn("SMTP weg", self.abruf()["statusfehler"])
        for _ in range(4):
            self.abruf()
        self.assertEqual(self.senden.call_count, 3)
        self.assertIsNone(self.sb.bewertung_mail_am)


class ClientTest(TestCase):
    def test_pfade(self):
        c = ShopwareClient(Shop(url="https://shop.example.test"))
        with mock.patch.object(c, "api") as api:
            c.zahlungsstatus_setzen("t1", "paid", mail=False)
            c.lieferstatus_setzen("d1", "ship")
        self.assertEqual([a.args for a in api.call_args_list], [
            ("POST", "/api/_action/order_transaction/t1/state/paid", {"sendMail": False}),
            ("POST", "/api/_action/order_delivery/d1/state/ship", {})])

    def test_massgebende_zahlung(self):
        def t(id_, zustand, am):
            return {"id": id_, "createdAt": am, "stateMachineState": {"technicalName": zustand}}
        self.assertEqual(zahlung_der_bestellung({"transactions": [t("neu", "open", "2"), t("alt", "cancelled", "1")]})["id"], "neu")
        self.assertEqual(zahlung_der_bestellung({"transactions": [t("a", "failed", "1"), t("b", "failed", "2")]})["id"], "b")
        self.assertIsNone(zahlung_der_bestellung({"transactions": []}))
