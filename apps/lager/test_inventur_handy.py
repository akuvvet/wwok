"""Inventur am Handy: Scannen, Zählungen addieren, Korrigieren und Buchen über den Weg der Zählliste (Auftrag 24.12.2026)."""
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, ArtikelMandant, Steuersatz

from .models import Bewegungsart, Lagerbewegung, Zaehlung, bestand
from .services import buche_manuell, zaehlung_addieren


@override_settings(SECURE_SSL_REDIRECT=False)
class InventurHandyTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.m2 = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=D("19"))
        self.a = Artikel.objects.create(nummer="NT1", bezeichnung="Netzteil", ean="4001234567890", steuersatz=st)
        self.leistung = Artikel.objects.create(nummer="D1", bezeichnung="Montage", typ="L", steuersatz=st)
        ArtikelMandant.objects.create(artikel=self.a, mandant=self.m, lagerplatz="R1-2")
        buche_manuell(self.m, self.a, Bewegungsart.WARENEINGANG, D("5"))
        self.user = get_user_model().objects.create_user("t", password="x" * 14)
        self.anmelden(self.m)

    def anmelden(self, mandant):
        self.client.force_login(self.user)
        s = self.client.session
        s["mandant_id"] = mandant.pk
        s.save()

    def suche(self, code):
        return self.client.get(reverse("lager:inventur_handy_artikel"), {"code": code}).json()

    def zaehle(self, menge="1", artikel=None, mandant=None):
        return self.client.post(reverse("lager:inventur_handy_zaehlen"), {
            "artikel": (artikel or self.a).pk, "menge": menge, "mandant": (mandant or self.m).pk}).json()

    def korrigiere(self, z, menge="", alt=None, aktion="aendern", mandant=None):
        return self.client.post(reverse("lager:inventur_handy_korrigieren"), {
            "zaehlung": z.pk, "menge": menge, "alt": str(z.menge) if alt is None else alt, "aktion": aktion,
            "mandant": (mandant or self.m).pk}).json()

    def buchen(self, menge, soll="5.000", handy=None):
        daten = {f"gezaehlt_{self.a.pk}": menge, f"soll_{self.a.pk}": soll}
        if handy is not None:
            daten[f"zaehlung_{self.a.pk}"] = handy
        return self.client.post(reverse("lager:inventur_liste"), daten, follow=True)

    def test_seite_mit_scanfeld_und_knopf_in_der_zaehlliste(self):
        r = self.client.get(reverse("lager:inventur_handy"))
        self.assertContains(r, 'id="code" data-scan')
        self.assertContains(r, "window.wwokScan = einrichten")
        self.assertContains(self.client.get(reverse("lager:inventur_liste")), reverse("lager:inventur_handy"))

    def test_nachschlagen_ueber_ean_und_nummer_bucht_nichts(self):
        for code in ("4001234567890", " nt1 "):
            d = self.suche(code)
            self.assertTrue(d["ok"])
            self.assertEqual((d["artikel"]["nummer"], d["artikel"]["soll"], d["artikel"]["gezaehlt"], d["artikel"]["platz"]),
                             ("NT1", "5", "0", "R1-2"))
        self.assertFalse(Zaehlung.objects.exists())

    def test_unbekannter_code_und_leistung_buchen_nichts(self):
        for code in ("999", "D1", "400123456"):  # auch kein Teiltreffer
            d = self.suche(code)
            self.assertFalse(d["ok"])
            self.assertIn("Unbekannter Code", d["meldung"])
        self.assertFalse(self.zaehle(artikel=self.leistung)["ok"])
        self.assertFalse(Zaehlung.objects.exists())
        self.assertEqual(Lagerbewegung.objects.count(), 1)

    def test_gleiche_ean_zweimal_fragt_nach(self):
        Artikel.objects.create(nummer="NT2", bezeichnung="Netzteil 2", ean="4001234567890", steuersatz=Steuersatz.objects.first())
        d = self.suche("4001234567890")
        self.assertFalse(d["ok"])
        self.assertEqual(len(d["auswahl"]), 2)

    def test_scan_addiert_und_bucht_noch_nicht(self):
        self.zaehle("1")
        d = self.zaehle("2,5")
        self.assertEqual(d["artikel"]["gezaehlt"], "3,5")
        self.assertIn("NT1", d["liste"])
        self.assertEqual(Zaehlung.objects.get().menge, D("3.5"))
        self.assertEqual(bestand(self.m, self.a), D("5"))

    def test_zwei_geraete_addieren_sich(self):
        zweiter = get_user_model().objects.create_user("u", password="x" * 14)
        zaehlung_addieren(self.m, self.a, D("3"), self.user)
        zaehlung_addieren(self.m, self.a, D("4"), zweiter)
        z = Zaehlung.objects.get()
        self.assertEqual((z.menge, z.soll, z.benutzer), (D("7"), D("5"), zweiter))

    def test_ungueltige_mengen(self):
        for menge in ("", "0", "-1", "abc", "4001234567890"):
            self.assertFalse(self.zaehle(menge)["ok"], menge)
        self.assertFalse(Zaehlung.objects.exists())

    def test_korrigieren_und_verwerfen(self):
        self.zaehle("3")
        z = Zaehlung.objects.get()
        self.assertTrue(self.korrigiere(z, "2")["ok"])
        z.refresh_from_db()
        self.assertEqual(z.menge, D("2"))
        self.assertFalse(self.korrigiere(z, "-1")["ok"])
        self.assertTrue(self.korrigiere(z, aktion="verwerfen")["ok"])
        self.assertFalse(Zaehlung.objects.exists())

    def test_korrektur_auf_altem_stand_wird_abgelehnt(self):
        self.zaehle("3")
        z = Zaehlung.objects.get()
        self.zaehle("1")  # ein anderes Gerät zählt weiter
        d = self.korrigiere(z, "1", alt="3.000")
        self.assertFalse(d["ok"])
        self.assertIn("weitergezählt", d["meldung"])
        self.assertEqual(Zaehlung.objects.get().menge, D("4"))

    def test_pruefen_und_buchen_ueber_die_zaehlliste(self):
        self.zaehle("7")
        r = self.client.get(reverse("lager:inventur_handy_pruefen"))
        self.assertContains(r, 'name="gezaehlt_%d" value="7.000"' % self.a.pk)
        self.assertContains(r, 'name="zaehlung_%d" value="7.000"' % self.a.pk)
        self.buchen("7.000", handy="7.000")
        self.assertEqual(bestand(self.m, self.a), D("7"))
        self.assertEqual(Lagerbewegung.objects.filter(art=Bewegungsart.INVENTUR).get().menge, D("2"))
        self.assertFalse(Zaehlung.objects.exists())
        self.assertContains(self.buchen("7.000", soll="7.000", handy="7.000"), "schon gebucht")
        self.assertEqual(Lagerbewegung.objects.filter(art=Bewegungsart.INVENTUR).count(), 1)

    def test_weitergezaehlt_nach_der_pruefliste_wird_nicht_gebucht(self):
        self.zaehle("2")
        self.zaehle("1")
        self.assertContains(self.buchen("2.000", handy="2.000"), "inzwischen geändert")
        self.assertEqual((bestand(self.m, self.a), Zaehlung.objects.get().menge), (D("5"), D("3")))

    def test_bestandsaenderung_waehrend_des_zaehlens(self):
        self.zaehle("5")
        buche_manuell(self.m, self.a, Bewegungsart.EIGENVERBRAUCH, D("1"))
        self.assertIn("seit der ersten Zählung", self.suche("NT1")["artikel"]["hinweis"])
        self.assertContains(self.client.get(reverse("lager:inventur_handy_pruefen")), "bitte neu zählen")
        self.assertContains(self.buchen("5.000", handy="5.000"), "seit dem Öffnen")
        self.assertEqual(bestand(self.m, self.a), D("4"))
        self.assertTrue(Zaehlung.objects.exists())

    def test_zaehlliste_ersetzt_die_handy_zaehlung(self):
        self.zaehle("2")
        self.assertContains(self.buchen("6"), "durch die Zählliste ersetzt")
        self.assertFalse(Zaehlung.objects.exists())

    def test_anderer_mandant_nicht_erreichbar(self):
        self.zaehle("2")
        z = Zaehlung.objects.get()
        self.anmelden(self.m2)
        d = self.suche("NT1")
        self.assertEqual((d["artikel"]["gezaehlt"], d["artikel"]["soll"], d["artikel"]["platz"]), ("0", "0", ""))
        self.assertNotContains(self.client.get(reverse("lager:inventur_handy")), 'name="zaehlung" value="%d"' % z.pk)
        self.assertFalse(self.korrigiere(z, aktion="verwerfen", mandant=self.m2)["ok"])
        self.assertEqual(Zaehlung.objects.get().menge, D("2"))
        # Seite noch für OKAY offen, in einem anderen Tab auf ZONE gewechselt: nichts speichern
        self.assertFalse(self.zaehle("1", mandant=self.m)["ok"])
        self.assertEqual(Zaehlung.objects.count(), 1)

    def test_ohne_anmeldung(self):
        self.client.logout()
        r = self.client.post(reverse("lager:inventur_handy_zaehlen"), {"artikel": self.a.pk, "menge": "1", "mandant": self.m.pk})
        self.assertEqual(r.status_code, 302)
        self.assertFalse(Zaehlung.objects.exists())
