"""Wunsch des Nutzers 03.12.2026: In Artikel & Bestand sind alle Spalten sortierbar, und die Spalte „Update“ zeigt, wann der EK
zuletzt aktualisiert wurde (Preisliste eingelesen, sonst letzte EK-Änderung)."""
import re
from datetime import datetime, timezone as tz
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, ArtikelLieferant, EkHerkunft, Lieferant, Steuersatz

from .models import Bewegungsart
from .services import buche_manuell


@override_settings(SECURE_SSL_REDIRECT=False)
class SortierungTest(TestCase):
    def setUp(self):
        st = Steuersatz.objects.get(nummer=1)
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        lf = Lieferant.objects.create(nummer="L1", name1="KOSATEC")
        self.a = Artikel.objects.create(nummer="A1", bezeichnung="Zange", steuersatz=st, ek_manuell=D("30"), vk1=D("50"),
                                        ek_herkunft=EkHerkunft.MANUELL, ek_geaendert_am=datetime(2026, 11, 20, 9, tzinfo=tz.utc))
        self.b = Artikel.objects.create(nummer="A2", bezeichnung="Akku", steuersatz=st, vk1=D("20"))
        ArtikelLieferant.objects.create(artikel=self.b, lieferant=lf, bestellnummer="K-1", ek=D("10"),
                                        aktualisiert_am=datetime(2026, 12, 3, 6, tzinfo=tz.utc))
        self.c = Artikel.objects.create(nummer="A3", bezeichnung="Maus", steuersatz=st, vk1=D("35"))  # ohne EK
        buche_manuell(self.m, self.b, Bewegungsart.WARENEINGANG, D("5"))
        buche_manuell(self.m, self.c, Bewegungsart.WARENEINGANG, D("2"))
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.m.standard_vk = 1
        self.m.save()

    def reihenfolge(self, sort=""):
        html = self.client.get(reverse("lager:uebersicht"), {"sort": sort} if sort else {}).content.decode()
        return [n for n in re.findall(r'class="artikellink" href="[^"]+">(A\d)</a>', html)], html

    def test_spalten_sortieren(self):
        self.assertEqual(self.reihenfolge()[0], ["A1", "A2", "A3"])
        self.assertEqual(self.reihenfolge("-nummer")[0], ["A3", "A2", "A1"])
        self.assertEqual(self.reihenfolge("bezeichnung")[0], ["A2", "A3", "A1"])
        self.assertEqual(self.reihenfolge("vk")[0], ["A2", "A3", "A1"])
        self.assertEqual(self.reihenfolge("-lager")[0], ["A2", "A3", "A1"])
        self.assertEqual(self.reihenfolge("frei")[0], ["A1", "A3", "A2"])
        self.assertEqual(self.reihenfolge("ek")[0], ["A2", "A1", "A3"])  # ohne EK ans Ende
        self.assertEqual(self.reihenfolge("-ek")[0], ["A1", "A2", "A3"])
        self.assertEqual(self.reihenfolge("-update")[0], ["A2", "A1", "A3"])
        self.assertEqual(self.reihenfolge("unsinn")[0], ["A1", "A2", "A3"])

    def test_kopf_und_update_spalte(self):
        _, html = self.reihenfolge("ek")
        self.assertIn('href="?sort=-ek">EK netto ▲</a>', html)  # zweiter Klick: absteigend
        self.assertIn('href="?sort=update">Update </a>', html)
        self.assertIn('<input type="hidden" name="sort" value="ek">', html)  # bleibt beim Filtern erhalten
        self.assertIn(">03.12.2026</span>", html)  # Preisliste eingelesen
        self.assertIn(">20.11.2026</span>", html)  # manuelle EK-Änderung

    def test_sortierung_mit_blaettern_und_filter(self):
        html = self.client.get(reverse("lager:uebersicht"), {"sort": "-vk", "bestand": "1"}).content.decode()
        self.assertEqual(re.findall(r'class="artikellink" href="[^"]+">(A\d)</a>', html), ["A3", "A2"])  # A1 ohne Bestand fehlt
        self.assertIn('href="?bestand=1&amp;sort=vk">VK1 netto ▼</a>', html)  # Filter bleibt beim Umsortieren
