"""Wunsch des Nutzers 02.12.2026: Artikeldaten aus Artikel & Bestand exportieren (CSV/Excel), passend zum Artikelimport."""
import io
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Hersteller, PreisVorgabe, Steuersatz

from .artikel_export import IMPORT_KOPF, KOPF


class ArtikelExportTest(TestCase):
    def setUp(self):
        PreisVorgabe.objects.all().delete()
        PreisVorgabe.objects.create(aufschlag_vk1=D("20"), aufschlag_vk2=D("20"), aufschlag_vk3=D("50"), mindest_rohertrag=0)
        st = Steuersatz.objects.get(nummer=1)
        hp = Hersteller.objects.create(name="HP")
        Artikel.objects.create(nummer="00123", bezeichnung="Tinte Cyan", steuersatz=st, hersteller=hp, herstellernummer="CD972AE",
                               ek_manuell=D("10"))
        Artikel.objects.create(nummer="00124", bezeichnung="Maus", steuersatz=st, ek_manuell=D("5"), vk3=D("9.99"))
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def test_csv_ganze_gefilterte_liste(self):
        r = self.client.get(reverse("lager:uebersicht"), {"q": "tinte", "ausgabe": "csv"})
        self.assertEqual(r["Content-Disposition"], 'attachment; filename="artikel-okay-' + r["Content-Disposition"].split("okay-")[1])
        text = r.content.decode("utf-8-sig").splitlines()
        self.assertEqual(text[0].split(";"), KOPF)
        self.assertEqual(len(text), 2)  # nur die Tinte
        zeile = dict(zip(KOPF, text[1].split(";")))
        self.assertEqual((zeile["Nummer"], zeile["Hersteller"], zeile["EK"], zeile["VK3"]), ("00123", "HP", "10", ""))  # VK3 leer = Aufschlag
        self.assertEqual((zeile["EK-Quelle"], zeile["VK1 aktuell"], zeile["VK3 aktuell"], zeile["Bestand"]), ("manuell", "12", "15", "0"))

    def test_excel_und_knopf(self):
        from openpyxl import load_workbook
        seite = self.client.get(reverse("lager:uebersicht"), {"q": "maus"}).content.decode()
        self.assertIn("?q=maus&amp;ausgabe=xlsx", seite)
        r = self.client.get(reverse("lager:uebersicht"), {"ausgabe": "xlsx"})
        blatt = load_workbook(io.BytesIO(r.content)).active
        self.assertEqual([c.value for c in blatt[1]], KOPF)
        self.assertEqual(blatt["A2"].value, "00123")  # Nummer bleibt Text (führende Nullen)
        maus = [c.value for c in blatt[3]]
        self.assertEqual((maus[KOPF.index("VK3")], maus[KOPF.index("VK3 aktuell")]), (9.99, 9.99))

    def test_kopf_passt_zum_artikelimport(self):
        from apps.stammdaten.leistung_import import kopfname, spalten_finden
        from apps.stammdaten.models import Artikeltyp
        spalten = spalten_finden(KOPF, Artikeltyp.A)
        self.assertTrue({"ek_manuell", "vk1", "vk3", "hersteller", "herstellernummer"} <= set(spalten))
        for name in KOPF[len(IMPORT_KOPF):]:  # Info-Spalten werden beim Import nicht gelesen
            self.assertNotIn(KOPF.index(name), spalten.values(), kopfname(name))
