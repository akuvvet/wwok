"""SEO-Texte für Katalogartikel: Excel-Export, Import mit Vorschau, Senden beim Katalogabgleich, Übernahme beim Wareneingang."""
import io
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from apps.einkauf import services as einkauf
from apps.stammdaten.models import Artikel

from . import katalog_seo
from .models import KatalogArtikel, KatalogSeo, Shop
from .test_katalog import Basis, KatalogClient


def xlsx(zeilen) -> bytes:
    wb = Workbook()
    for z in zeilen:
        wb.active.append(z)
    puffer = io.BytesIO()
    wb.save(puffer)
    return puffer.getvalue()


class KatalogSeoBasis(Basis):
    def ka(self, nummer, aktiv=True, eintrag=None):
        return KatalogArtikel.objects.create(shop=self.shop, nummer=nummer, produkt_id=f"id-{nummer}", im_shop_aktiv=aktiv,
                                             preislistenartikel=eintrag, regel=self.regel, gemeldeter_preis=D("14.28"))


class ExportTest(KatalogSeoBasis):
    def test_nur_aktive_mit_angaben_und_vorhandenen_seo_texten(self):
        self.ka("M1", eintrag=self.p("1", "M1", bezeichnung="Maus USB", ean="400"))
        self.ka("M2", aktiv=False)
        KatalogSeo.objects.create(shop=self.shop, nummer="M1", meta_titel="Maus kaufen")
        ws = load_workbook(io.BytesIO(katalog_seo.exportieren(self.shop))).active
        zeilen = list(ws.iter_rows(values_only=True))
        self.assertEqual(list(zeilen[0]), katalog_seo.EXPORT_KOPF)
        self.assertEqual(len(zeilen), 2)  # M2 ist nicht im Shop aktiv
        zeile = dict(zip(zeilen[0], zeilen[1]))
        self.assertEqual((zeile["Produktnummer"], zeile["Hersteller"], zeile["Bezeichnung (Preisliste)"], zeile["EAN"]),
                         ("M1", "Lenovo", "Maus USB", "400"))
        self.assertEqual((zeile["Lieferant"], zeile["Kategorie im Shop"], zeile["Katalogregel"]), ("API", "Mäuse", "Mäuse"))
        self.assertEqual(zeile["Metatitel"], "Maus kaufen")
        self.assertIsNone(zeile["Meta-Description"])

    def test_andere_shops_fehlen(self):
        anderer = Shop.objects.create(mandant=self.m, name="Zweiter", url="https://zwei.example.test", client_id="x")
        KatalogArtikel.objects.create(shop=anderer, nummer="FREMD", produkt_id="f")
        self.ka("M1")
        ws = load_workbook(io.BytesIO(katalog_seo.exportieren(self.shop))).active
        self.assertEqual([r[0] for r in ws.iter_rows(min_row=2, values_only=True)], ["M1"])


class ImportTest(KatalogSeoBasis):
    KOPF = ["Produktnummer", "Bezeichnung (Preisliste)", "Metatitel", "Meta-Description", "Suchbegriffe", "Kurzbeschreibung", "Hinweis"]

    def test_vorschau_und_uebernehmen(self):
        self.ka("M1")
        self.ka("M2", aktiv=False)  # auch inaktive Katalogartikel dürfen Texte bekommen
        KatalogSeo.objects.create(shop=self.shop, nummer="M2", meta_titel="alt", meta_description="bleibt")
        datei = xlsx([self.KOPF,
                      ["m1", "x", "Maus kaufen", "Gute Maus", "maus, usb", "Kurz", "Bild prüfen"],
                      ["M2", "x", "neu", "", "", "", ""],
                      ["M3", "x", "unbekannt", "", "", "", ""],
                      ["M1", "x", "doppelt", "", "", "", ""],
                      ["", "x", "ohne Nummer", "", "", "", ""]])
        plan = katalog_seo.planen(self.shop, "seo.xlsx", datei)
        self.assertEqual(len(plan["aenderungen"]), 2)
        self.assertEqual(len(plan["fehler"]), 3)
        self.assertEqual(plan["hinweise"], ["M1: Bild prüfen"])
        self.assertFalse(KatalogSeo.objects.filter(nummer="M1").exists())  # Vorschau speichert nichts
        self.assertEqual(katalog_seo.ausfuehren(self.shop, plan), 2)
        m1 = KatalogSeo.objects.get(shop=self.shop, nummer="M1")  # Schreibweise des Katalogartikels
        self.assertEqual((m1.meta_titel, m1.meta_description, m1.keywords, m1.kurzbeschreibung), ("Maus kaufen", "Gute Maus", "maus, usb", "Kurz"))
        self.assertTrue(m1.offen)
        m2 = KatalogSeo.objects.get(nummer="M2")
        self.assertEqual((m2.meta_titel, m2.meta_description), ("neu", "bleibt"))  # leere Zelle lässt den alten Wert
        self.assertEqual(katalog_seo.planen(self.shop, "seo.xlsx", datei)["unveraendert"], 2)  # nochmal: nichts zu tun

    def test_export_ausgefuellt_wieder_einlesen(self):
        self.ka("M1", eintrag=self.p("1", "M1"))
        wb = load_workbook(io.BytesIO(katalog_seo.exportieren(self.shop)))
        kopf = [c.value for c in wb.active[1]]
        wb.active.cell(row=2, column=kopf.index("Metatitel") + 1, value="Lenovo Maus günstig")
        puffer = io.BytesIO()
        wb.save(puffer)
        plan = katalog_seo.planen(self.shop, "export.xlsx", puffer.getvalue())
        self.assertEqual(plan["felder"], ["Metatitel", "Meta-Description", "Meta-Keywords", "Suchbegriffe", "Kurzbeschreibung"])
        katalog_seo.ausfuehren(self.shop, plan)
        self.assertEqual(KatalogSeo.objects.get().meta_titel, "Lenovo Maus günstig")

    def test_ohne_nummer_oder_seo_spalte(self):
        with self.assertRaisesMessage(katalog_seo.ImportFehler, "Produktnummer"):
            katalog_seo.planen(self.shop, "a.xlsx", xlsx([["Bezeichnung", "Metatitel"], ["x", "y"]]))
        with self.assertRaisesMessage(katalog_seo.ImportFehler, "Keine SEO-Spalte"):
            katalog_seo.planen(self.shop, "a.xlsx", xlsx([["Produktnummer", "Preis"], ["x", "1"]]))


class SendenTest(Basis):
    def test_neuer_katalogartikel_bekommt_seo_texte(self):
        self.p("1", "M1")
        KatalogSeo.objects.create(shop=self.shop, nummer="m1", meta_titel="Maus kaufen", meta_description="Beschreibung",
                                  meta_keywords="maus", keywords="maus, usb", kurzbeschreibung="Kurz & gut")
        erg, client = self.senden()
        self.assertEqual(erg["neu"], 1)
        p = client.gesendet[0]
        self.assertEqual((p["metaTitle"], p["metaDescription"], p["keywords"], p["customSearchKeywords"]),
                         ("Maus kaufen", "Beschreibung", "maus", ["maus", "usb"]))
        self.assertTrue(p["description"].startswith("<p>Kurz &amp; gut</p>"))
        self.assertIn("Gute Maus", p["description"])  # Icecat-Text bleibt darunter
        self.assertFalse(KatalogSeo.objects.get().offen)

    def test_geaenderte_texte_gehen_beim_naechsten_lauf_hinaus(self):
        self.p("1", "M1")
        _, client = self.senden()
        self.assertNotIn("metaTitle", client.gesendet[0])
        plan = katalog_seo.planen(self.shop, "s.xlsx", xlsx([["Produktnummer", "Metatitel"], ["M1", "Maus kaufen"]]))
        katalog_seo.ausfuehren(self.shop, plan)
        erg, _ = self.senden(client)
        self.assertEqual(erg["aktualisiert"], 1)
        self.assertEqual(client.gesendet[-1]["metaTitle"], "Maus kaufen")
        self.assertNotIn("description", client.gesendet[-1])  # ohne Kurzbeschreibung bleibt die Beschreibung im Shop
        erg, _ = self.senden(client)
        self.assertEqual((erg["aktualisiert"], erg["unveraendert"]), (0, 1))  # schon gesendet

    def test_shopfelder_kurzbeschreibung_html_bleibt(self):
        seo = KatalogSeo(meta_titel="x" * 300, kurzbeschreibung="<b>fett</b>")
        felder = katalog_seo.shopfelder(seo, "<p>Icecat</p>")
        self.assertEqual(len(felder["metaTitle"]), 255)
        self.assertEqual(felder["description"], "<b>fett</b>\n\n<p>Icecat</p>")
        self.assertNotIn("metaDescription", felder)


class WareneingangTest(Basis):
    def test_eigener_artikel_uebernimmt_leere_seo_felder(self):
        e = self.p("1", "M1")
        KatalogSeo.objects.create(shop=self.shop, nummer="M1", meta_titel="Maus kaufen", keywords="maus")
        a = einkauf.artikel_aus_preisliste(e)
        a.refresh_from_db()
        self.assertEqual((a.meta_titel, a.keywords), ("Maus kaufen", "maus"))

    def test_vorhandener_artikel_wird_nicht_ueberschrieben(self):
        a = Artikel(nummer="A1", typ="A", bezeichnung="X", meta_titel="eigener")
        KatalogSeo.objects.create(shop=self.shop, nummer="M1", meta_titel="fremd", meta_description="neu")
        self.assertTrue(katalog_seo.auf_artikel_uebertragen(a, "M1", speichern=False))
        self.assertEqual((a.meta_titel, a.meta_description), ("eigener", "neu"))
        self.assertFalse(katalog_seo.auf_artikel_uebertragen(a, "", speichern=False))


class VerwaltungTest(KatalogSeoBasis):
    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))

    def test_knoepfe_und_export(self):
        self.ka("M1")
        seite = self.client.get(reverse("admin:shop_katalogartikel_changelist"))
        self.assertContains(seite, "Excel-Export")
        self.assertContains(seite, "SEO-Import")
        antwort = self.client.get(reverse("admin:shop_katalogartikel_export"))  # nur ein Shop: ohne Auswahl
        self.assertEqual(antwort.status_code, 200)
        self.assertIn("Katalogartikel-SEO-webshop", antwort["Content-Disposition"])
        self.assertEqual(load_workbook(io.BytesIO(antwort.content)).active["A2"].value, "M1")

    def test_import_vorschau_und_bestaetigen(self):
        self.ka("M1")
        url = reverse("admin:shop_katalogartikel_seo_import")
        datei = xlsx([["Produktnummer", "Metatitel"], ["M1", "Maus kaufen"]])
        seite = self.client.post(url, {"shop": self.shop.pk, "datei": SimpleUploadedFile("s.xlsx", datei)})
        self.assertContains(seite, "1 Katalogartikel übernehmen")
        self.assertFalse(KatalogSeo.objects.exists())
        daten = seite.context["daten"]
        antwort = self.client.post(url, {"shop": self.shop.pk, "daten": daten, "dateiname": "s.xlsx", "bestaetigen": "1"})
        self.assertRedirects(antwort, reverse("admin:shop_katalogartikel_changelist"))
        self.assertEqual(KatalogSeo.objects.get().meta_titel, "Maus kaufen")

    def test_ohne_recht_kein_import(self):
        nutzer = get_user_model().objects.create_user("lager", password="x" * 14, is_staff=True)
        self.client.force_login(nutzer)
        self.assertEqual(self.client.get(reverse("admin:shop_katalogartikel_seo_import")).status_code, 403)
        self.assertEqual(self.client.get(reverse("admin:shop_katalogartikel_export")).status_code, 403)
