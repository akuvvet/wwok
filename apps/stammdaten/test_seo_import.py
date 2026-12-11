"""SEO-Import mit Vorschau (Wunsch des Nutzers 10.12.2026) und Kurzbeschreibung in der Shop-Beschreibung."""
import base64
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.shop.services import beschreibung

from . import seo_import
from .models import Artikel, Steuersatz

KOPF = ('"Artikel";"Herst.-Nr.";"Bezeichnung (alt)";"Kategorie";"SEO-Produktname";"Meta-Titel";"Zeichen Titel";'
        '"Meta-Description";"Zeichen Description";"Kurzbeschreibung";"Meta-Keywords";"Suchbegriffe";"SEO-URL";"Hinweis"\r\n')


def zeile(nummer, titel="Titel", hinweis="", name="Neuer Name"):
    return (f'"{nummer}";"X1";"alt";"Gehäuse › Netzteil";"{name}";"{titel}";"5";"Beschreibung {nummer}";"14";'
            f'"<p><strong>{name}</strong></p><ul><li>600 W</li></ul>";"netzteil, psu";"psu, 600w";"neuer-name/";"{hinweis}"\r\n')


def datei(*zeilen):
    return ("﻿" + KOPF + "".join(zeilen)).encode("utf-8")


@override_settings(SECURE_SSL_REDIRECT=False)
class SeoImportTest(TestCase):
    def setUp(self):
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.a = Artikel.objects.create(nummer="20950", bezeichnung="Netzteil alt", steuersatz=st, meta_titel="bisher")
        self.g = Artikel.objects.create(nummer="30000", typ="G", bezeichnung="PC-Paket", steuersatz=st)
        Artikel.objects.create(nummer="9000", typ="L", bezeichnung="Einrichtung", steuersatz=st)
        self.inhalt = datei(zeile("20950", hinweis="EK liegt über VK – Preis prüfen"), zeile("30000"), zeile("9000"), zeile("11111"))

    def test_vorschau_aendert_nichts_und_meldet_alles(self):
        plan = seo_import.planen("seo.csv", self.inhalt)
        self.assertEqual([e["artikel"].nummer for e in plan["aenderungen"]], ["20950", "30000"])
        self.assertEqual(len(plan["fehler"]), 2)  # Leistung und unbekannte Nummer
        self.assertIn("Leistung", plan["fehler"][0])
        self.assertIn("11111", plan["fehler"][1])
        self.assertEqual(plan["hinweise"], ["20950: EK liegt über VK – Preis prüfen"])
        self.assertNotIn("bezeichnung", plan["aenderungen"][0]["neu"])  # die Bezeichnung bleibt immer
        self.a.refresh_from_db()
        self.assertEqual(self.a.meta_titel, "bisher")

    def test_uebernehmen_schreibt_nur_seo_felder(self):
        seo_import.ausfuehren(seo_import.planen("seo.csv", self.inhalt))
        self.a.refresh_from_db()
        self.assertEqual((self.a.meta_titel, self.a.meta_description, self.a.meta_keywords, self.a.keywords),
                         ("Titel", "Beschreibung 20950", "netzteil, psu", "psu, 600w"))
        self.assertIn("<li>600 W</li>", self.a.kurzbeschreibung)
        self.assertEqual(self.a.bezeichnung, "Netzteil alt")
        self.assertIsNone(self.a.kategorie_id)  # Kategorie-Spalte wird nicht verwendet
        self.assertEqual(seo_import.planen("seo.csv", self.inhalt)["unveraendert"], 2)  # zweiter Lauf: nichts mehr zu tun

    def test_bezeichnung_nie_und_leere_zellen_lassen_wert_stehen(self):
        # Haken „SEO-Produktname als Bezeichnung“ entfernt (Entscheidung des Nutzers 11.12.2026): die Bezeichnung bleibt immer
        seo_import.ausfuehren(seo_import.planen("seo.csv", datei(zeile("20950", titel=""))))
        self.a.refresh_from_db()
        self.assertEqual((self.a.bezeichnung, self.a.meta_titel), ("Netzteil alt", "bisher"))

    def test_seite_ohne_haken_bezeichnung(self):
        self.client.force_login(get_user_model().objects.create_superuser("chef2", password="x" * 14))
        url = reverse("admin:stammdaten_artikel_seo_import")
        self.assertNotContains(self.client.get(url), 'name="bezeichnung"')
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.client.post(url, {"datei": SimpleUploadedFile("SEO.csv", self.inhalt), "bezeichnung": "1"})
        self.client.post(url, {"bestaetigen": "1", "bezeichnung": "1", "daten": base64.b64encode(self.inhalt).decode(), "dateiname": "SEO.csv"})
        self.a.refresh_from_db()
        self.assertEqual(self.a.bezeichnung, "Netzteil alt")  # auch ein mitgeschicktes Feld ändert nichts

    def test_ohne_nummernspalte_fehler(self):
        with self.assertRaises(seo_import.ImportFehler):
            seo_import.planen("seo.csv", "Nr X;Meta-Titel\r\n1;a\r\n".encode())

    def test_seite_in_der_verwaltung_vorschau_dann_uebernehmen(self):
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        r = self.client.get(reverse("admin:stammdaten_artikel_changelist"))
        self.assertContains(r, "SEO-Import")
        url = reverse("admin:stammdaten_artikel_seo_import")
        from django.core.files.uploadedfile import SimpleUploadedFile
        r = self.client.post(url, {"datei": SimpleUploadedFile("SEO-Metadaten.csv", self.inhalt)})
        self.assertContains(r, "2 Artikel übernehmen")
        self.assertContains(r, "EK liegt über VK")
        self.a.refresh_from_db()
        self.assertEqual(self.a.meta_titel, "bisher")
        r = self.client.post(url, {"bestaetigen": "1", "daten": base64.b64encode(self.inhalt).decode(), "dateiname": "SEO-Metadaten.csv"})
        self.assertRedirects(r, reverse("admin:stammdaten_artikel_changelist"))
        self.a.refresh_from_db()
        self.assertEqual(self.a.meta_titel, "Titel")

    def test_shop_beschreibung_mit_kurzbeschreibung(self):
        a = Artikel(nummer="1", bezeichnung="X", kurzbeschreibung="<p>Kurz</p>", bezeichnung_erweitert="Lang & breit")
        self.assertEqual(beschreibung(a), "<p>Kurz</p>\n\n<p>Lang &amp; breit</p>")
        a.bezeichnung_erweitert = "kurz"  # steht schon in der Kurzbeschreibung: nicht doppelt
        self.assertEqual(beschreibung(a), "<p>Kurz</p>")
        a.kurzbeschreibung = ""
        self.assertEqual(beschreibung(a), "<p>kurz</p>")
