"""Buchung eines Wareneingangs zurücknehmen (Entscheidung des Nutzers 01.12.2026): Bestand, Ø-EK, Bestellung, Seriennummern,
Sperren, nur Admin mit Pflichtgrund, danach löschbar."""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import AenderungsProtokoll, Mandant
from apps.lager.models import Bewegungsart, Lagerbewegung, Seriennummer, bestand
from apps.stammdaten.models import Artikel, ArtikelMandant, Lieferant, Steuersatz

from . import services
from .models import BestellStatus, Wareneingang


@override_settings(SECURE_SSL_REDIRECT=False)
class WareneingangZuruecknehmenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.lf = Lieferant.objects.create(nummer="L1", name1="API GmbH", kurzname="API")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.a = Artikel.objects.create(nummer="A1", bezeichnung="Maus", steuersatz=st)
        self.admin = get_user_model().objects.create_user("chef", password="x" * 14, is_staff=True)
        self.mitarbeiter = get_user_model().objects.create_user("t", password="x" * 14)
        # Altbestand: 2 Stück zu 10 €
        alt = services.wareneingang_anlegen(self.m, self.lf)
        services.wareneingang_erfassen(alt, self.a, Decimal("2"), Decimal("10"))
        services.wareneingang_buchen(alt, bestaetigt=True)
        # Bestellung über 3 Stück, geliefert mit dem zweiten Wareneingang zu 20 €
        self.b = services.bestellung_anlegen(self.m, self.lf)
        services.bestellposition(self.b, self.a, Decimal("3"), Decimal("20"))
        services.bestellen(self.b)
        self.we = services.wareneingang_anlegen(self.m, self.lf, bestellung=self.b)
        services.wareneingang_aus_bestellung(self.we)
        services.wareneingang_buchen(self.we, bestaetigt=True)
        self.b.refresh_from_db()

    def anmelden(self, benutzer):
        self.client.force_login(benutzer)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def zuruecknehmen(self, grund="falsch gebucht"):
        return self.client.post(reverse("einkauf:wareneingang_zuruecknehmen", args=[self.we.pk]), {"grund": grund}, follow=True)

    def test_bestand_ek_bestellung_und_protokoll(self):
        self.assertEqual(self.b.status, BestellStatus.GELIEFERT)
        self.assertEqual(bestand(self.m, self.a), Decimal("5"))
        self.assertEqual(ArtikelMandant.objects.get(artikel=self.a, mandant=self.m).ek_avg, Decimal("16.0000"))
        self.anmelden(self.admin)
        r = self.zuruecknehmen("Lieferung doppelt erfasst")
        self.assertContains(r, "zurückgenommen")
        self.we.refresh_from_db()
        self.b.refresh_from_db()
        self.assertFalse(self.we.gebucht)
        self.assertEqual(bestand(self.m, self.a), Decimal("2"))
        self.assertEqual(ArtikelMandant.objects.get(artikel=self.a, mandant=self.m).ek_avg, Decimal("10.0000"))
        self.assertEqual(self.b.status, BestellStatus.BESTELLT)
        self.assertEqual(self.b.positionen.get().geliefert, Decimal("0"))
        gegen = Lagerbewegung.objects.get(art=Bewegungsart.KORREKTUR)
        self.assertEqual(gegen.menge, Decimal("-3"))
        self.assertIn("Lieferung doppelt erfasst", gegen.bemerkung)
        eintrag = AenderungsProtokoll.objects.get(tabelle="einkauf.Wareneingang", aktion="zuruecknehmen")
        self.assertEqual(eintrag.nachher["grund"], "Lieferung doppelt erfasst")
        self.assertEqual(eintrag.benutzer, self.admin)

    def test_danach_loeschen_und_neu_buchen(self):
        self.anmelden(self.admin)
        self.zuruecknehmen()
        nummer = self.we.nummer
        self.client.post(reverse("einkauf:wareneingang_loeschen", args=[self.we.pk]), follow=True)
        self.assertFalse(Wareneingang.objects.filter(nummer=nummer).exists())
        self.b.refresh_from_db()
        self.assertEqual(self.b.positionen.get().offen, Decimal("3"))
        neu = services.wareneingang_anlegen(self.m, self.lf, bestellung=self.b)
        services.wareneingang_aus_bestellung(neu)
        services.wareneingang_buchen(neu, bestaetigt=True)
        self.assertEqual(bestand(self.m, self.a), Decimal("5"))

    def test_nur_admin(self):
        self.anmelden(self.mitarbeiter)
        self.assertNotContains(self.client.get(reverse("einkauf:wareneingang", args=[self.we.pk])), "Buchung zurücknehmen")
        r = self.zuruecknehmen()
        self.assertContains(r, "Admin")
        self.we.refresh_from_db()
        self.assertTrue(self.we.gebucht)

    def test_knopf_fuer_admin(self):
        self.anmelden(self.admin)
        self.assertContains(self.client.get(reverse("einkauf:wareneingang", args=[self.we.pk])), "Buchung zurücknehmen")

    def test_grund_ist_pflicht(self):
        with self.assertRaises(ValueError):
            services.wareneingang_zuruecknehmen(self.we, "  ", self.admin)
        self.assertEqual(bestand(self.m, self.a), Decimal("5"))

    def test_bestand_reicht_nicht(self):
        Lagerbewegung.objects.create(mandant=self.m, artikel=self.a, art=Bewegungsart.EIGENVERBRAUCH, menge=Decimal("-4"))
        with self.assertRaisesMessage(ValueError, "Lagerbestand reicht nicht"):
            services.wareneingang_zuruecknehmen(self.we, "x", self.admin)
        self.we.refresh_from_db()
        self.assertTrue(self.we.gebucht)

    def test_gesperrt_mit_rechnung(self):
        services.rechnung_erfassen(self.m, self.lf, "R-1", date.today(), Decimal("60"), Decimal("71.40"), wareneingaenge=[self.we])
        with self.assertRaisesMessage(ValueError, "Lieferantenrechnung"):
            services.wareneingang_zuruecknehmen(self.we, "x", self.admin)

    def test_ungebucht_nicht_moeglich(self):
        we = services.wareneingang_anlegen(self.m, self.lf)
        with self.assertRaisesMessage(ValueError, "nicht gebucht"):
            services.wareneingang_zuruecknehmen(we, "x", self.admin)

    def test_seriennummern_werden_entfernt_verkaufte_sperren(self):
        we = services.wareneingang_anlegen(self.m, self.lf)
        services.wareneingang_erfassen(we, self.a, Decimal("2"), Decimal("10"), seriennummern="SN1\nSN2")
        services.wareneingang_buchen(we, bestaetigt=True)
        sn = Seriennummer.objects.get(nummer="SN2")
        sn.status = Seriennummer.VERKAUFT if hasattr(Seriennummer, "VERKAUFT") else "verkauft"
        sn.save()
        with self.assertRaisesMessage(ValueError, "SN2"):
            services.wareneingang_zuruecknehmen(we, "x", self.admin)
        sn.status = Seriennummer.IM_LAGER
        sn.save()
        services.wareneingang_zuruecknehmen(we, "x", self.admin)
        self.assertFalse(Seriennummer.objects.filter(nummer__in=["SN1", "SN2"]).exists())
