"""Wunsch des Nutzers 10.12.2026: Artikel ohne Kategorie aufräumen. Artikel & Bestand filtert „– ohne Kategorie –“, und markierte
Artikel lassen sich auf einmal einer Kategorie zuordnen oder (nicht) aktiv setzen. Löschen gibt es dort bewusst nicht."""
import re

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import AenderungsProtokoll, Mandant
from apps.stammdaten.models import Artikel, Kategorie, Steuersatz


@override_settings(SECURE_SSL_REDIRECT=False)
class OhneKategorieTest(TestCase):
    def setUp(self):
        st = Steuersatz.objects.get(nummer=1)
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", standard_vk=3)
        self.pc = Kategorie.objects.create(nummer="130", name="PC-Systeme")
        self.mit = Artikel.objects.create(nummer="K1", bezeichnung="PC mit Kategorie", steuersatz=st, kategorie=self.pc)
        self.ohne1 = Artikel.objects.create(nummer="DT.R70EG.001", bezeichnung="Acer PC", steuersatz=st)
        self.ohne2 = Artikel.objects.create(nummer="O2", bezeichnung="Alter Artikel", steuersatz=st)
        self.leistung = Artikel.objects.create(nummer="L1", bezeichnung="Einrichtung", typ="L", steuersatz=st)
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def nummern(self, **params):
        html = self.client.get(reverse("lager:uebersicht"), params).content.decode()
        return re.findall(r'class="artikellink" href="[^"]+">([^<]+)</a>', html)

    def sammel(self, **daten):
        return self.client.post(reverse("lager:sammelaktion"), daten)

    def test_filter_ohne_kategorie(self):
        self.assertEqual(self.nummern(kategorie="ohne"), ["DT.R70EG.001", "O2"])  # Leistungen stehen nie in der Liste
        self.assertEqual(self.nummern(kategorie=str(self.pc.pk)), ["K1"])
        html = self.client.get(reverse("lager:uebersicht"), {"kategorie": "ohne"}).content.decode()
        self.assertIn('<option value="ohne" selected>– ohne Kategorie –</option>', html)
        self.assertIn('href="?kategorie=ohne&amp;ausgabe=ansicht_xlsx"', html)  # Export nimmt den Filter mit

    def test_export_ohne_kategorie(self):
        r = self.client.get(reverse("lager:uebersicht"), {"kategorie": "ohne", "ausgabe": "ansicht_csv"})
        text = r.content.decode("utf-8-sig")
        self.assertIn("DT.R70EG.001", text)
        self.assertNotIn("K1", text)

    def test_ankreuzfelder_und_leiste(self):
        html = self.client.get(reverse("lager:uebersicht")).content.decode()
        self.assertIn(f'name="artikel" value="{self.ohne1.pk}" form="sammel"', html)
        self.assertIn('id="sammel"', html)
        self.assertIn('value="nicht_aktiv"', html)
        self.assertNotIn('value="loeschen"', html)
        self.assertIn('value="aktiv"', self.client.get(reverse("lager:uebersicht"), {"nicht_aktiv": "1"}).content.decode())

    def test_kategorie_zuordnen_mit_protokoll(self):
        r = self.sammel(aktion="kategorie", ziel_kategorie=str(self.pc.pk), artikel=[self.ohne1.pk, self.ohne2.pk, self.mit.pk],
                        zurueck="kategorie=ohne")
        self.assertRedirects(r, reverse("lager:uebersicht") + "?kategorie=ohne", fetch_redirect_response=False)
        for a in (self.ohne1, self.ohne2):
            a.refresh_from_db()
            self.assertEqual(a.kategorie, self.pc)
        self.assertTrue(AenderungsProtokoll.objects.filter(tabelle="stammdaten.Artikel", datensatz_id=str(self.ohne1.pk), aktion="aendern").exists())
        meldung = [str(m) for m in r.wsgi_request._messages]
        self.assertEqual(meldung, ["2 Artikel der Kategorie PC-Systeme zugeordnet (1 waren schon dort)."])
        self.assertEqual(self.nummern(kategorie="ohne"), [])

    def test_ohne_kategoriewahl_nichts_geaendert(self):
        self.sammel(aktion="kategorie", ziel_kategorie="", artikel=[self.ohne1.pk])
        self.ohne1.refresh_from_db()
        self.assertIsNone(self.ohne1.kategorie)

    def test_nicht_aktiv_und_wieder_aktiv(self):
        self.sammel(aktion="nicht_aktiv", artikel=[self.ohne1.pk, self.ohne2.pk])
        self.assertEqual(self.nummern(kategorie="ohne"), [])
        self.assertEqual(self.nummern(kategorie="ohne", nicht_aktiv="1"), ["DT.R70EG.001", "O2"])
        self.sammel(aktion="aktiv", artikel=[self.ohne2.pk])
        self.assertEqual(self.nummern(kategorie="ohne"), ["O2"])

    def test_leistungen_und_fremde_eingaben_unberuehrt(self):
        self.sammel(aktion="kategorie", ziel_kategorie=str(self.pc.pk), artikel=[self.leistung.pk, "x", "999999"])
        self.leistung.refresh_from_db()
        self.assertIsNone(self.leistung.kategorie)
        r = self.sammel(aktion="loeschen", artikel=[self.ohne1.pk])
        self.assertTrue(Artikel.objects.filter(pk=self.ohne1.pk).exists())
        self.assertEqual([str(m) for m in r.wsgi_request._messages], ["Bitte zuerst Artikel ankreuzen.", "Unbekannte Aktion."])  # Leistung allein = nichts markiert
        r = self.sammel(aktion="nicht_aktiv", artikel=[self.ohne1.pk], zurueck="https://fremd.example/")
        self.assertEqual(r["Location"], reverse("lager:uebersicht"))  # kein Sprung auf fremde Adressen

    def test_nur_post_und_angemeldet(self):
        self.assertEqual(self.client.get(reverse("lager:sammelaktion")).status_code, 405)
        self.client.logout()
        self.sammel(aktion="nicht_aktiv", artikel=[self.ohne1.pk])
        self.ohne1.refresh_from_db()
        self.assertFalse(self.ohne1.nicht_aktiv)
