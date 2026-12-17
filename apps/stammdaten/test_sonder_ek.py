"""Entscheidung des Nutzers 10.12.2026: Ein günstigerer Fremdeinkauf wird als Sonder-EK mit Zeitraum eingetragen und ist dann der
maßgebende EK (ohne Enddatum, solange Bestand da ist). Die Maske zeigt im EK-Feld den gültigen EK statt eines alten Handwerts,
ein fester VK unter dem gültigen EK wird rot markiert (Maske, Artikelliste, Artikelseite, Glocke)."""
from datetime import date, timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.kern.models import Mandant
from apps.lager.models import Bewegungsart, Lagerbewegung

from .forms import ArtikelForm
from .models import (Artikel, ArtikelLieferant, EkHerkunft, Lieferant, Steuersatz, _ek_quelle, ek_je_artikel, sonder_ek_gilt,
                     vk_unter_ek)


class SonderEkTest(TestCase):
    def setUp(self):
        cache.clear()
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.get(nummer=1)
        kosatec = Lieferant.objects.create(nummer="L1", name1="KOSATEC", kurzname="KOSATEC")
        self.hdd = Artikel.objects.create(nummer="22633", bezeichnung="HDD 1TB", steuersatz=st, ek_manuell=D("60.50"),
                                          vk1=D("68.75"), vk2=D("68.75"), vk3=D("68.75"),
                                          durchschnitts_ek=D("106.50"), ek_herkunft=EkHerkunft.IMPORT)
        ArtikelLieferant.objects.create(artikel=self.hdd, lieferant=kosatec, bestellnummer="143959", ek=D("106.50"))
        self.heute = timezone.localdate()

    def anmelden(self):
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def test_ohne_sonder_ek_gilt_der_import_ek(self):
        self.assertEqual(_ek_quelle(self.hdd), (D("106.50"), "Preisimport"))
        self.assertEqual(vk_unter_ek(self.hdd, D("106.50")), [1, 2, 3])

    def test_sonder_ek_mit_zeitraum_ist_massgebend(self):
        self.hdd.sonder_ek, self.hdd.sonder_ek_bis = D("60.50"), self.heute + timedelta(days=5)
        self.hdd.save()
        self.assertEqual(_ek_quelle(self.hdd), (D("60.50"), "Sonder-EK"))
        self.assertEqual(ek_je_artikel([self.hdd])[self.hdd.pk], (D("60.50"), "Sonder-EK"))
        self.assertEqual(vk_unter_ek(self.hdd, D("60.50")), [])  # 68,75 liegt über dem Sonder-EK: keine Warnung

    def test_sonder_ek_abgelaufen_oder_noch_nicht_begonnen(self):
        self.hdd.sonder_ek, self.hdd.sonder_ek_bis = D("60.50"), self.heute - timedelta(days=1)
        self.assertFalse(sonder_ek_gilt(self.hdd))
        self.assertEqual(_ek_quelle(self.hdd)[0], D("106.50"))
        self.hdd.sonder_ek_von, self.hdd.sonder_ek_bis = self.heute + timedelta(days=1), None
        self.assertFalse(sonder_ek_gilt(self.hdd, bestand=D("3")))

    def test_ohne_enddatum_nur_solange_bestand(self):
        self.hdd.sonder_ek = D("60.50")
        self.hdd.save()
        self.assertEqual(_ek_quelle(self.hdd)[0], D("106.50"))  # kein Bestand: Preislisten-EK
        Lagerbewegung.objects.create(mandant=self.m, artikel=self.hdd, art=Bewegungsart.ANFANGSBESTAND, menge=D("2"))
        self.assertEqual(_ek_quelle(self.hdd), (D("60.50"), "Sonder-EK"))
        self.assertEqual(ek_je_artikel([self.hdd])[self.hdd.pk][0], D("60.50"))
        Lagerbewegung.objects.create(mandant=self.m, artikel=self.hdd, art=Bewegungsart.EIGENVERBRAUCH, menge=D("-2"))
        self.assertEqual(_ek_quelle(self.hdd)[0], D("106.50"))  # verkauft: wieder der Preislisten-EK
        self.assertEqual(ek_je_artikel([self.hdd])[self.hdd.pk][0], D("106.50"))

    def test_teurer_sonder_ek_zaehlt_nicht(self):
        self.hdd.sonder_ek, self.hdd.sonder_ek_bis = D("120"), date(2099, 1, 1)
        self.assertEqual(_ek_quelle(self.hdd)[0], D("106.50"))

    def test_preiseinheit_beim_vergleich(self):
        self.hdd.preiseinheit, self.hdd.vk1, self.hdd.vk2, self.hdd.vk3 = 10, D("1100"), None, None  # 110 € je Stück
        self.assertEqual(vk_unter_ek(self.hdd, D("106.50")), [])

    def test_maske_zeigt_gueltigen_ek_gesperrt_und_behaelt_handwert(self):
        form = ArtikelForm(instance=self.hdd)
        feld = form.fields["ek_manuell"]
        self.assertTrue(feld.disabled)
        self.assertEqual(form.initial["ek_manuell"], D("106.50"))
        self.assertIn("Eingetragener EK 60,50 € zählt nicht", feld.help_text)
        self.assertTrue(form.fields["vk1"].ek_rot)
        self.assertIn("unter dem EK 106,50", form.fields["vk1"].help_text)
        # Speichern ändert den gespeicherten Handwert nicht (das Feld ist nur Anzeige)
        daten = {n: form[n].value() for n in form.fields if form[n].value() is not None and not form.fields[n].disabled}
        daten.update({"fix_vk1": "vk", "fix_vk2": "vk", "fix_vk3": "vk", "vk1": "110", "vk2": "110", "vk3": "110"})
        gesendet = ArtikelForm(data=daten, instance=Artikel.objects.get(pk=self.hdd.pk))
        self.assertTrue(gesendet.is_valid(), gesendet.errors)
        gesendet.save()
        self.hdd.refresh_from_db()
        self.assertEqual(self.hdd.ek_manuell, D("60.50"))
        self.assertEqual(self.hdd.vk1, D("110"))

    def test_manueller_ek_bleibt_eingabefeld(self):
        self.hdd.durchschnitts_ek, self.hdd.ek_herkunft = None, EkHerkunft.MANUELL
        self.hdd.save()
        ArtikelLieferant.objects.filter(artikel=self.hdd).delete()
        self.assertFalse(ArtikelForm(instance=self.hdd).fields["ek_manuell"].disabled)

    def test_liste_artikelseite_und_glocke(self):
        self.anmelden()
        liste = self.client.get(reverse("lager:uebersicht")).content.decode()
        self.assertIn("68,75 ⚠", liste)
        self.assertIn("VK unter EK (1)", liste)  # Glocke
        nur = self.client.get(reverse("lager:uebersicht") + "?vk_unter_ek=1").content.decode()
        self.assertIn("22633", nur)
        seite = self.client.get(reverse("lager:artikel", args=[self.hdd.pk])).content.decode()
        self.assertIn("Verkauf mit Verlust", seite)
        # VK korrigiert: Glocke verschwindet sofort (Zwischenspeicher wird beim Speichern geleert)
        self.hdd.vk1 = self.hdd.vk2 = self.hdd.vk3 = D("129.99")
        self.hdd.save()
        liste = self.client.get(reverse("lager:uebersicht")).content.decode()
        self.assertNotIn("VK unter EK (", liste)
        self.assertNotIn("⚠</span>", liste)


class GuenstigsterEkHinweisTest(TestCase):
    """Wunsch des Nutzers 10.12.2026: Der Hinweis nennt, wo der günstigste EK importiert wurde."""

    def test_hinweis_nennt_lieferant_bestellnummer_und_import(self):
        from apps.einkauf.models import Preislistenprofil

        from .models import guenstigster_ek_hinweis
        st = Steuersatz.objects.get(nummer=1)
        api = Lieferant.objects.create(nummer="L2", name1="API GmbH", kurzname="API")
        kosatec = Lieferant.objects.create(nummer="L1", name1="Kosatec", kurzname="KOSATEC")
        a = Artikel.objects.create(nummer="22852", bezeichnung="Patchkabel 50 m", steuersatz=st,
                                   durchschnitts_ek=D("33.30"), ek_herkunft=EkHerkunft.IMPORT)
        self.assertEqual(guenstigster_ek_hinweis(a), "")
        geaendert = timezone.make_aware(timezone.datetime(2026, 12, 2, 2, 9))
        lauf = timezone.make_aware(timezone.datetime(2026, 12, 10, 2, 9))
        Preislistenprofil.objects.create(lieferant=api, name="Api", sp_bestellnummer="1", sp_ek="2", letzter_lauf=lauf)
        ArtikelLieferant.objects.create(artikel=a, lieferant=api, bestellnummer="238214", ek=D("33.30"), preisliste="Api",
                                        aktualisiert_am=geaendert)
        ArtikelLieferant.objects.create(artikel=a, lieferant=kosatec, bestellnummer="21251150", ek=D("37.34"))
        text = guenstigster_ek_hinweis(a)
        self.assertIn("33,30 € bei API, Bestell-Nr. 238214", text)
        self.assertIn("„Api“ zuletzt eingelesen am 10.12.2026 02:09", text)
        self.assertIn("zuletzt geändert am 02.12.2026", text)
        self.assertIn("Bestell-Nr. 238214", ArtikelForm(instance=a).fields["ek_manuell"].help_text)


class SonderEkLiveTest(TestCase):
    """Wunsch des Nutzers 17.12.2026: Sonder-EK und Aufschläge rechnen in der Maske live; die Maske bekommt dafür den EK ohne
    Sonder-EK, den Bestand und das heutige Datum."""

    def test_maske_liefert_daten_fuer_die_live_rechnung(self):
        st = Steuersatz.objects.get(nummer=1)
        a = Artikel.objects.create(nummer="22633", bezeichnung="HDD", steuersatz=st, durchschnitts_ek=D("106.50"),
                                   ek_herkunft=EkHerkunft.IMPORT, sonder_ek=D("60.50"), sonder_ek_bis=date(2099, 1, 1))
        html = str(ArtikelForm(instance=a)["vk1"]) + str(ArtikelForm(instance=a)["sonder_ek"])
        self.assertIn('data-ek="60.50', html)  # gültiger EK (Sonder-EK)
        self.assertIn('data-ek-basis="106.50', html)  # EK ohne Sonder-EK: läuft der Sonder-EK live ab, rechnet die Maske damit
        self.assertIn('data-ek-quelle-basis="Preisimport"', html)
        self.assertIn(f'data-heute="{timezone.localdate().isoformat()}"', html)
        self.assertIn('data-bestand="0"', html)

    def test_skript_rechnet_sonder_ek_live(self):
        from django.template.loader import render_to_string
        js = render_to_string("stammdaten/_preiskopplung.html")
        self.assertIn("function sonderEk()", js)
        self.assertIn("['sonder_ek', 'sonder_ek_von', 'sonder_ek_bis']", js)
        self.assertIn("function warnen()", js)
