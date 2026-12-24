"""Schnellbedienung: Treffer über Telefon, E-Mail, Ansprechpartner, Seriennummer, Sendungsnummer und Kundenreferenz."""
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.einkauf.models import Wareneingang
from apps.kern.models import Mandant
from apps.kern.schnellsuche import suchen, telefon_kern
from apps.lager.models import Seriennummer
from apps.stammdaten.models import Ansprechpartner, Artikel, Kunde, Lieferant, Steuersatz
from apps.verkauf.models import Beleg, Belegart, Versand
from apps.werkstatt.models import Reparatur


@override_settings(SECURE_SSL_REDIRECT=False)
class SucheKontakteTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.fremd = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.kunde = Kunde.objects.create(nummer="10001", name1="Muster GmbH", ort="Hamburg", telefon="+49 (0)221 / 12 34-567",
                                          email="buchhaltung@muster.test")
        self.lieferant = Lieferant.objects.create(nummer="70001", name1="Großhandel AG", telefon="0212 998877")
        self.ap = Ansprechpartner.objects.create(kunde=self.kunde, vorname="Sabine", nachname="Beispiel", mobil="0176 55 44 33 22",
                                                 email="s.beispiel@privat.test")
        self.artikel = Artikel.objects.create(nummer="A1", bezeichnung="Laptop", steuersatz=Steuersatz.objects.get(nummer=1))
        self.client.force_login(get_user_model().objects.create_user("anna", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def gruppe(self, q, gruppe, mandant=None):
        return [t for t in suchen(q, mandant or self.m) if t["gruppe"] == gruppe]

    def test_telefon_kern(self):
        for eingabe in ("0221 1234567", "+49 221 123 4567", "0049221/1234567"):
            self.assertEqual(telefon_kern(eingabe), "2211234567", eingabe)
        for eingabe in ("10001", "RE2026-00001", "Muster", "0221"):
            self.assertEqual(telefon_kern(eingabe), "", eingabe)

    def test_telefon_und_mobil_in_allen_schreibweisen(self):
        for q in ("0221 1234567", "+49 221 1234567", "0049 221-1234567", "1234567"):
            treffer = self.gruppe(q, "Kunde")
            self.assertEqual(len(treffer), 1, q)
            self.assertIn("Telefon", treffer[0]["zusatz"])
        mobil = self.gruppe("+49 176 55443322", "Kunde")
        self.assertEqual(mobil[0]["zusatz"], "Ansprechpartner Sabine Beispiel")
        self.assertEqual(len(self.gruppe("0212998877", "Lieferant")), 1)
        self.assertEqual(self.gruppe("0999 1234567", "Kunde"), [])

    def test_email_und_ansprechpartner(self):
        for q in ("buchhaltung@muster", "s.beispiel@privat", "sabine beispiel", "Beispiel"):
            treffer = self.gruppe(q, "Kunde")
            self.assertEqual([t["url"] for t in treffer], [reverse("verkauf:kunde", args=[self.kunde.pk])], q)
        Ansprechpartner.objects.create(lieferant=self.lieferant, nachname="Vertrieb", telefon="030 7654321")
        self.assertEqual(len(self.gruppe("0307654321", "Lieferant")), 1)

    def test_anonymisierte_bleiben_verborgen(self):
        Kunde.objects.filter(pk=self.kunde.pk).update(anonymisiert=True)
        for q in ("0221 1234567", "Beispiel", "buchhaltung@muster"):
            self.assertEqual(self.gruppe(q, "Kunde"), [], q)

    def test_seriennummer_ziel_je_nach_stand_und_mandant(self):
        lf = self.lieferant
        we = Wareneingang.objects.create(mandant=self.m, lieferant=lf, nummer="WE1")
        sn = Seriennummer.objects.create(mandant=self.m, artikel=self.artikel, nummer="SN-ABC-999", wareneingang=we)
        self.assertEqual(self.gruppe("abc-999", "Seriennummer")[0]["url"], reverse("einkauf:wareneingang", args=[we.pk]))
        Seriennummer.objects.filter(pk=sn.pk).update(wareneingang=None)
        self.assertEqual(self.gruppe("abc-999", "Seriennummer")[0]["url"], reverse("lager:artikel", args=[self.artikel.pk]))
        self.assertEqual(self.gruppe("abc-999", "Seriennummer", self.fremd), [])
        self.assertEqual(self.gruppe("999", "Seriennummer"), [])  # zu kurz

    def test_werkstatt_seriennummer(self):
        r = Reparatur.objects.create(mandant=self.m, kunde=self.kunde, nummer="W1", geraet="PC", seriennummer="XYZ12345")
        self.assertEqual(self.gruppe("xyz123", "Werkstatt")[0]["url"], reverse("werkstatt:detail", args=[r.pk]))

    def test_sendungsnummer_und_kundenreferenz_nur_eigener_mandant(self):
        b = Beleg.objects.create(mandant=self.m, art=Belegart.LIEFERSCHEIN, kunde=self.kunde, nummer="LS1", referenz="PO-4711")
        Versand.objects.create(beleg=b, sendungsnummer="00340434161094000000")
        treffer = self.gruppe("0034 0434 1610", "Sendung")
        self.assertEqual(treffer[0]["url"], reverse("verkauf:beleg_versand", args=[b.pk]))
        beleg = self.gruppe("po-4711", "Beleg")
        self.assertEqual(beleg[0]["url"], reverse("verkauf:beleg", args=[b.pk]))
        self.assertIn("Ref. PO-4711", beleg[0]["zusatz"])
        for q in ("0034 0434 1610", "po-4711"):
            self.assertFalse([t for t in suchen(q, self.fremd) if t["gruppe"] in ("Sendung", "Beleg")], q)

    def test_zahl_der_abfragen_bleibt_klein_und_unabhaengig_von_den_treffern(self):
        def zaehlen(q):
            with CaptureQueriesContext(connection) as c:
                suchen(q, self.m)
            return len(c)
        vorher = zaehlen("0221 1234567")
        for i in range(20):
            k = Kunde.objects.create(nummer=f"2{i:04}", name1=f"K{i}", telefon="0221 1234567")
            Ansprechpartner.objects.create(kunde=k, nachname="X", telefon="0221 1234567")
        self.assertEqual(zaehlen("0221 1234567"), vorher)
        self.assertLessEqual(vorher, 10)  # eine je Quelle, keine je Treffer
        self.assertEqual(len(self.gruppe("0221 1234567", "Kunde")), 6)  # je Gruppe begrenzt
        self.assertEqual(suchen("a", self.m), [])
