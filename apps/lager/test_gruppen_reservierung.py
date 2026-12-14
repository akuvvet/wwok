"""Gruppen reservieren „alles oder nichts“ (Entscheidung des Nutzers 14.12.2026): Fehlt eine Komponente, hält keine Komponente
der Gruppe Bestand fest – z. B. bleibt Windows für andere Kunden frei; sind alle da, reservieren alle zusammen."""
from datetime import date, timedelta
from decimal import Decimal as D

from django.test import TestCase

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Kunde, Lieferant, Preislistenartikel, Steuersatz
from apps.verkauf.models import Beleg, Belegart, Position

from .models import Bewegungsart, gruppen_reservierung, reserviert, verfuegbar
from .services import buche_manuell, fehlbestand


class GruppenReservierungTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.k1 = Kunde.objects.create(nummer="1", name1="Erster")
        self.k2 = Kunde.objects.create(nummer="2", name1="Zweiter")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=D("19"))
        self.win = Artikel.objects.create(nummer="A1", bezeichnung="Windows 11 Home", steuersatz=st, vk1=D("100"))
        self.cpu = Artikel.objects.create(nummer="A2", bezeichnung="Ryzen 5", steuersatz=st, vk1=D("150"))
        self.montage = Artikel.objects.create(nummer="L1", typ="L", bezeichnung="Montage", steuersatz=st, vk1=D("50"))
        self.g = Artikel.objects.create(nummer="G1", typ="G", bezeichnung="PC Home", steuersatz=st, vk1=D("400"))
        buche_manuell(self.m, self.win, Bewegungsart.WARENEINGANG, D("1"))  # Windows da, CPU nicht

    def system(self, kunde=None, datum=None, cpu=True, p=None):
        b = Beleg.objects.create(mandant=self.m, art=Belegart.AUFTRAG, kunde=kunde or self.k1, belegdatum=datum or date.today() - timedelta(days=10))
        kopf = Position.objects.create(beleg=b, typ="G", artikel=self.g, bezeichnung="PC Home", menge=D("1"), einzelpreis=D("400"), pos=1)
        Position.objects.create(beleg=b, gruppe=kopf, artikel=self.win, bezeichnung="Windows 11 Home", menge=D("1"), einzelpreis=D("0"), pos=1)
        if cpu:
            Position.objects.create(beleg=b, gruppe=kopf, artikel=self.cpu, bezeichnung="Ryzen 5", menge=D("1"), einzelpreis=D("0"), pos=1)
        if p is not None:
            Position.objects.create(beleg=b, gruppe=kopf, typ="P", preisliste_artikel=p, bezeichnung=p.bezeichnung, menge=D("1"),
                                    einzelpreis=D("0"), pos=1)
        Position.objects.create(beleg=b, gruppe=kopf, artikel=self.montage, bezeichnung="Montage", menge=D("1"), einzelpreis=D("0"), pos=1)
        return b, kopf

    def einzeln(self, kunde=None):
        b = Beleg.objects.create(mandant=self.m, art=Belegart.LIEFERSCHEIN, kunde=kunde or self.k2)
        Position.objects.create(beleg=b, artikel=self.win, bezeichnung="Windows 11 Home", menge=D("1"), einzelpreis=D("100"))
        return b

    def test_fehlende_komponente_gibt_windows_frei(self):
        _, kopf = self.system()
        gruppen_reservierung(self.m)
        kopf.refresh_from_db()
        self.assertTrue(kopf.gruppe_wartet)
        self.assertEqual(kopf.gruppe_fehlt, "Ryzen 5")
        self.assertEqual((reserviert(self.m, self.win), verfuegbar(self.m, self.win)), (D("0"), D("1")))
        self.assertEqual(fehlbestand(self.einzeln()), [])  # anderer Kunde kann Windows kaufen
        self.assertEqual(reserviert(self.m, self.win, mit_wartenden=True), D("1"))  # Bedarf für den Bestellvorschlag bleibt

    def test_alle_da_reservieren_zusammen(self):
        _, kopf = self.system()
        buche_manuell(self.m, self.cpu, Bewegungsart.WARENEINGANG, D("1"))
        gruppen_reservierung(self.m)
        kopf.refresh_from_db()
        self.assertFalse(kopf.gruppe_wartet)
        self.assertEqual((reserviert(self.m, self.win), reserviert(self.m, self.cpu)), (D("1"), D("1")))
        self.assertTrue(fehlbestand(self.einzeln()))  # jetzt für das System reserviert

    def test_wareneingang_loest_neuverteilung_aus(self):
        from django.db import connection
        connection.run_on_commit.clear()  # der Aufruf aus setUp liefe im TestCase nie (keine echte Transaktion) und blockierte den nächsten
        with self.captureOnCommitCallbacks(execute=True):
            _, kopf = self.system()
        kopf.refresh_from_db()
        self.assertTrue(kopf.gruppe_wartet)
        with self.captureOnCommitCallbacks(execute=True):
            buche_manuell(self.m, self.cpu, Bewegungsart.WARENEINGANG, D("1"))
        kopf.refresh_from_db()
        self.assertFalse(kopf.gruppe_wartet)

    def test_aeltere_bestellung_zuerst(self):
        buche_manuell(self.m, self.cpu, Bewegungsart.WARENEINGANG, D("1"))  # nur ein Satz für zwei Systeme
        _, neu = self.system(kunde=self.k2, datum=date.today() - timedelta(days=2))
        _, alt = self.system(datum=date.today() - timedelta(days=9))
        gruppen_reservierung(self.m)
        alt.refresh_from_db()
        neu.refresh_from_db()
        self.assertEqual((alt.gruppe_wartet, neu.gruppe_wartet), (False, True))
        self.assertIn("Windows 11 Home", neu.gruppe_fehlt)

    def test_einzelposition_geht_vor(self):
        buche_manuell(self.m, self.cpu, Bewegungsart.WARENEINGANG, D("1"))
        b = Beleg.objects.create(mandant=self.m, art=Belegart.AUFTRAG, kunde=self.k2, belegdatum=date.today())
        Position.objects.create(beleg=b, artikel=self.win, bezeichnung="Windows 11 Home", menge=D("1"), einzelpreis=D("100"))
        _, kopf = self.system()
        gruppen_reservierung(self.m)
        kopf.refresh_from_db()
        self.assertTrue(kopf.gruppe_wartet)
        self.assertEqual(kopf.gruppe_fehlt, "Windows 11 Home")

    def test_preislistenkomponente_zaehlt_als_fehlend(self):
        lief = Lieferant.objects.create(nummer="L1", name1="API", kurzname="API")
        p = Preislistenartikel.objects.create(lieferant=lief, bestellnummer="B1", bezeichnung="RAM 16GB", ek=D("40"), bestand=10)
        _, kopf = self.system(cpu=False, p=p)
        gruppen_reservierung(self.m)
        kopf.refresh_from_db()
        self.assertTrue(kopf.gruppe_wartet)
        self.assertEqual(kopf.gruppe_fehlt, "RAM 16GB")
        self.assertEqual(reserviert(self.m, self.win), D("0"))

    def test_haken_r_von_hand_zaehlt_nicht_mit(self):
        b, kopf = self.system()
        b.positionen.filter(artikel=self.cpu).update(reservieren=False)  # CPU wartet von Hand auf den Wareneingang
        gruppen_reservierung(self.m)
        kopf.refresh_from_db()
        self.assertFalse(kopf.gruppe_wartet)
        self.assertEqual(reserviert(self.m, self.win), D("1"))

    def test_bestellung_zeigt_wartet(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse
        b, _ = self.system()
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        r = self.client.get(reverse("verkauf:beleg", args=[b.pk]))
        self.assertContains(r, "wartet auf: Ryzen 5 – nichts reserviert")
        self.assertContains(r, "Gruppe wartet auf andere Komponenten")
