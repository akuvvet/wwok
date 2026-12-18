"""Einlesen der Kategorietexte aus JSON (kategorie_texte_laden): Zuordnung über Nummer oder Namen, nur leere Felder."""
import io
import json

from django.core.management import call_command
from django.test import TestCase

from .management.commands.kategorie_texte_laden import STANDARD, laden
from .models import Kategorie


class KategorieTexteLadenTest(TestCase):
    def setUp(self):
        self.bild = Kategorie.objects.create(nummer="101", name="Bildschirme", online=True)
        self.laptop = Kategorie.objects.create(nummer="999001", name="Laptop", online=True, meta_titel="eigener Titel")

    def daten(self):
        return {"kategorien": [
            {"nummer": "101", "namen": ["Monitore"], "kurzbeschreibung": "Monitore.", "meta_titel": "Monitore kaufen",
             "keywords": "Monitor", "meta_description": "Viele Monitore."},
            {"namen": ["Laptop"], "kurzbeschreibung": "Laptops.", "meta_titel": "Laptops kaufen", "keywords": "", "meta_description": "Laptops."},
            {"nummer": "777", "namen": ["Gibt es nicht"], "meta_titel": "x"}]}

    def test_nummer_und_name_nur_leere_felder(self):
        erg = laden(self.daten())
        self.bild.refresh_from_db()
        self.laptop.refresh_from_db()
        self.assertEqual((self.bild.meta_titel, self.bild.kurzbeschreibung), ("Monitore kaufen", "Monitore."))
        self.assertEqual((self.laptop.meta_titel, self.laptop.kurzbeschreibung), ("eigener Titel", "Laptops."))  # vorhandener Titel bleibt
        self.assertEqual(erg["nicht_gefunden"], ["777"])
        self.assertEqual(len(laden(self.daten())["geaendert"]), 0)  # zweiter Lauf ändert nichts

    def test_ueberschreiben(self):
        laden(self.daten(), ueberschreiben=True)
        self.laptop.refresh_from_db()
        self.assertEqual(self.laptop.meta_titel, "Laptops kaufen")

    def test_doppelter_name_wird_nicht_geraten(self):
        Kategorie.objects.create(name="Laptop")
        Kategorie.objects.filter(pk=self.laptop.pk).update(nummer=None)
        erg = laden({"kategorien": [{"namen": ["Laptop"], "meta_description": "x"}]})
        self.assertEqual(erg["nicht_gefunden"], ["Laptop"])

    def test_befehl_probe_speichert_nichts_und_datei_ist_gueltig(self):
        aus = io.StringIO()
        call_command("kategorie_texte_laden", "--probe", stdout=aus)
        self.assertIn("Würde ändern", aus.getvalue())
        self.bild.refresh_from_db()
        self.assertEqual(self.bild.meta_titel, "")
        eintraege = json.loads(STANDARD.read_text(encoding="utf-8"))["kategorien"]
        self.assertGreater(len(eintraege), 50)
        for e in eintraege:  # Suchmaschinen kürzen längere Titel und Beschreibungen
            self.assertLessEqual(len(e["meta_titel"]), 60, e["meta_titel"])
            self.assertLessEqual(len(e["meta_description"]), 160, e["meta_titel"])
            self.assertTrue(e.get("nummer") or e.get("namen"))
