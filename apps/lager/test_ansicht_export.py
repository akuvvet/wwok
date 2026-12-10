"""Wunsch des Nutzers 04.12.2026: In Artikel & Bestand steht zwischen Bezeichnung und Onl. die Herstellernummer (als Text, per Klick
kopierbar, sortierbar), und die Tabelle lässt sich so, wie sie zu sehen ist, kopieren oder als Excel/CSV exportieren – die ganze
gefilterte Liste in der gewählten Sortierung."""
import io
import re
from datetime import datetime, timezone as tz
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, EkHerkunft, Kategorie, Steuersatz

from .models import Bewegungsart
from .services import buche_manuell


@override_settings(SECURE_SSL_REDIRECT=False)
class AnsichtExportTest(TestCase):
    def setUp(self):
        st = Steuersatz.objects.get(nummer=1)
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", standard_vk=3)
        werkzeug = Kategorie.objects.create(nummer="120", name="Werkzeug")
        self.zangen = Kategorie.objects.create(nummer="120101", name="Zangen", eltern=werkzeug)
        self.a = Artikel.objects.create(nummer="A1", bezeichnung="Zange", steuersatz=st, kategorie=self.zangen, ek_manuell=D("30"), vk3=D("50"),
                                        herstellernummer="Z-900", ek_herkunft=EkHerkunft.MANUELL,
                                        ek_geaendert_am=datetime(2026, 11, 20, 9, tzinfo=tz.utc))
        self.b = Artikel.objects.create(nummer="A2", bezeichnung="Akku; 12V", steuersatz=st, vk3=D("20.5"), herstellernummer="0012345")
        self.c = Artikel.objects.create(nummer="A3", bezeichnung="Maus", steuersatz=st, vk3=D("35"))  # ohne Herstellernummer
        buche_manuell(self.m, self.b, Bewegungsart.WARENEINGANG, D("5"))
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def get(self, **params):
        return self.client.get(reverse("lager:uebersicht"), params)

    def test_spalte_herstellernummer(self):
        html = self.get().content.decode()
        self.assertIn('href="?sort=herst">Herst.-Nr. </a>', html)
        self.assertLess(html.index("Bezeichnung "), html.index("Herst.-Nr. "))
        self.assertLess(html.index("Herst.-Nr. "), html.index("Onl. "))
        self.assertIn('<span class="herstnr" data-kopieren title="Klicken zum Kopieren">Z-900</span>', html)
        self.assertIn('colspan="12"', self.get(q="gibtesnicht").content.decode())

    def test_nach_herstellernummer_sortieren_leere_zuletzt(self):
        def reihenfolge(sort):
            return re.findall(r'class="artikellink" href="[^"]+">(A\d)</a>', self.get(sort=sort).content.decode())
        self.assertEqual(reihenfolge("herst"), ["A2", "A1", "A3"])
        self.assertEqual(reihenfolge("-herst"), ["A1", "A2", "A3"])

    def test_knoepfe_nehmen_filter_und_sortierung_mit(self):
        html = self.get(q="a", sort="-vk").content.decode()
        self.assertIn('data-tabelle-kopieren="?q=a&amp;sort=-vk&amp;ausgabe=ansicht_text"', html)
        self.assertIn('href="?q=a&amp;sort=-vk&amp;ausgabe=ansicht_xlsx"', html)
        self.assertIn('href="?q=a&amp;ausgabe=xlsx"', html)  # Export für den Import bleibt

    def test_tabelle_kopieren_ganze_liste_in_sortierung(self):
        r = self.get(sort="-vk", ausgabe="ansicht_text")
        self.assertEqual(r["Content-Type"], "text/plain; charset=utf-8")
        zeilen = r.content.decode().split("\r\n")
        self.assertEqual(zeilen[0].split("\t"), ["Artikel", "Bezeichnung", "Herst.-Nr.", "Kategorie", "Onl.", "VK3 netto", "Lager", "Res.",
                                                 "Frei", "Rep.", "EK netto", "Update"])
        self.assertEqual([z.split("\t")[0] for z in zeilen[1:4]], ["A1", "A3", "A2"])
        a1 = zeilen[1].split("\t")
        self.assertEqual(a1[:6], ["A1", "Zange", "Z-900", "Werkzeug › Zangen", "nein", "50"])
        self.assertEqual((a1[10], a1[11]), ("30", "20.11.2026"))
        a2 = zeilen[3].split("\t")
        self.assertEqual((a2[2], a2[3], a2[5], a2[6], a2[8]), ("0012345", "", "20,5", "5", "5"))

    def test_csv_und_excel(self):
        r = self.get(ausgabe="ansicht_csv")
        self.assertIn('filename="artikel-bestand-okay-', r["Content-Disposition"])
        text = r.content.decode("utf-8-sig")
        self.assertIn('A2;"Akku; 12V";0012345;;', text)
        from openpyxl import load_workbook
        r = self.get(ausgabe="ansicht_xlsx", q="Zange")
        blatt = load_workbook(io.BytesIO(r.content)).active
        self.assertEqual([c.value for c in blatt[1]][:5], ["Artikel", "Bezeichnung", "Herst.-Nr.", "Kategorie", "Onl."])
        self.assertEqual(blatt.max_row, 2)  # nur der gefilterte Artikel
        self.assertEqual((blatt["A2"].value, blatt["C2"].value, blatt["D2"].value, blatt["F2"].value), ("A1", "Z-900", "Werkzeug › Zangen", 50))

    def test_spalte_kategorie_mit_pfad(self):
        """Wunsch des Nutzers 10.12.2026: zwischen Herst.-Nr. und Onl. die Kategorie, beim Überfahren der ganze Pfad."""
        html = self.get().content.decode()
        self.assertLess(html.index("Herst.-Nr. "), html.index("Kategorie </a>"))
        self.assertLess(html.index("Kategorie </a>"), html.index("Onl. "))
        self.assertIn('<span class="kategorie-name" title="Werkzeug › Zangen">Zangen</span>', html)
        reihenfolge = re.findall(r'class="artikellink" href="[^"]+">(A\d)</a>', self.get(sort="kategorie").content.decode())
        self.assertEqual(reihenfolge[0], "A1")  # Artikel ohne Kategorie zuletzt
