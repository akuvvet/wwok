"""Filtermerkmale (Shopware-Eigenschaften) für Notebooks und PC-Systeme (Wunsch des Nutzers 18.12.2026, Version 0.62.26)."""
from decimal import Decimal as D
from importlib import import_module

from django.apps import apps as django_apps
from django.test import SimpleTestCase, TestCase

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Kategorie, Steuersatz, Systemplatz
from apps.stammdaten.test_systeme import SystemBasis

from . import katalog, merkmale, services
from .models import KatalogArtikel, KatalogRegel, Shop, ShopArtikel
from .test_katalog import Basis as KatalogBasis, KatalogClient
from .tests import FakeClient


def werte(text):
    return {k: v[0] for k, v in merkmale.aus_text(text).items()}


class ErkennungTest(SimpleTestCase):
    def test_notebook_bezeichnungen_wie_im_bestand(self):
        self.assertEqual(werte("Notebook Lenovo 15,6\"  V15 i5 13420H/8GB/512GB SSD/ Win11 Pro/ Office 2024"), {
            "cpu": "Intel Core i5", "ram": "8 GB", "ssd": "512 GB", "os": "Windows 11 Pro", "office": "mit Office", "display": "15–16 Zoll"})
        self.assertEqual(werte("Notebook Lenovo V15 G4 AMN RYZ5-7520U/8GB/matt/W11Home black"), {
            "cpu": "AMD Ryzen 5", "ram": "8 GB", "os": "Windows 11 Home", "office": "ohne Office"})
        self.assertEqual(werte("Notebook 15,6\" Asus ExpertBook C5-210H/16GB/512GB/nOS")["os"], "ohne Betriebssystem")
        self.assertEqual(werte("Notebook Fujitsu Lifebook 14\" - CPU i5- 16GB RAM - 256GB SSD-  Win 11 Pro")["display"], "14 Zoll")

    def test_prozessor_serien(self):
        for text, serie in (("Core Ultra 7 155H", "Intel Core Ultra 7"), ("Intel Core 5 120U", "Intel Core 5"), ("i7-13620H", "Intel Core i7"),
                            ("AMD Ryzen AI 9 HX 370", "AMD Ryzen AI 9"), ("Ryzen 7 7735HS", "AMD Ryzen 7"), ("Celeron N4500", "Intel Celeron"),
                            ("Intel N100 8GB", "Intel N-Serie")):
            self.assertEqual(merkmale.cpu(text), serie, text)
        self.assertEqual(merkmale.cpu("Asus ExpertBook C5-210H"), "")  # nicht sicher: nichts raten

    def test_grafikspeicher_und_festplatte_zaehlen_nicht(self):
        w = werte("MSI Katana 17 i7-13620H 32GB DDR5 1TB RTX 4070 GDDR6 8GB Windows 11 Home")
        self.assertEqual((w["ram"], w["ssd"], w["grafik"], w["display"] if "display" in w else ""), ("32 GB", "1 TB", "RTX 4070", ""))
        self.assertEqual(werte("ASUS 15,6\" Ryzen 7 RTX 4060 8GB, 16GB, 512GB SSD")["ram"], "16 GB")
        self.assertNotIn("ssd", werte("Notebook 17,3\" i3 8GB 1TB HDD"))

    def test_display_in_stufen_und_onboard_nur_wenn_genannt(self):
        self.assertEqual(werte("13,3\" i5 8GB")["display"], "bis 13,9 Zoll")
        self.assertEqual(werte("17,3 Zoll i5 8GB")["display"], "ab 17 Zoll")
        self.assertNotIn("grafik", werte("Lenovo 15,6\" i5 16GB 512GB SSD"))
        self.assertEqual(werte("Lenovo 15,6\" i5 16GB 512GB SSD Intel Iris Xe")["grafik"], "Onboard-Grafik")

    def test_ohne_prozessor_und_arbeitsspeicher_keine_merkmale(self):
        self.assertEqual(werte("Apple Pencil (2nd Generation) für iPad Pro 11\" und 12,9\""), {})
        self.assertEqual(werte("Apple iPad Air 13 M3 Wi-Fi 256GB (spacegrau)"), {})

    def test_ssd_groessen(self):
        self.assertEqual(merkmale.ssd("16GB/1024GB SSD"), "1 TB")
        self.assertEqual(merkmale.ssd("SSD 2TB"), "2 TB")
        self.assertEqual(merkmale.ssd("i5 / 16GB / 512 SSD"), "512 GB")
        self.assertEqual(merkmale.ssd("i5 / 16GB / 1 SSD"), "1 TB")
        # Anschluss und Modellnummer sind keine Größe (Meldung des Nutzers 21.12.2026: 500-GB-SSD stand mit 4 TB im Shop)
        for text, soll in (("SSD 500GB MSI Spatium M452 (M.2 2280) PCIe Gen4 x4 NVMe", "500 GB"), ("SSD 1TB Gen 4 NVMe", "1 TB"),
                           ("SSD 2TB PCIe 4.0 NVMe", "2 TB"), ("SSD 1TB M.2 WD Green 2280 NVMe SN3000", "1 TB"),
                           ("SSD M.2 2TB WD Green SN3000 NVMe PCIe 4.0 x 4", "2 TB"), ("Gehäuse für M.2 NVMe SSD", "")):
            self.assertEqual(merkmale.ssd(text), soll, text)

    def test_ram_kit_zaehlt_zusammen(self):
        for text, soll in (("Asus NUC 15 PRO+ 2x 16 GB RAM 1 TB SSD", "32 GB"), ("PC i5 16GB (2x8GB) DDR5 512GB SSD", "16 GB"),
                           ("PC i5 1x16GB DDR4", "16 GB"), ("PC i5 8GB RAM 512GB SSD", "8 GB")):
            self.assertEqual(merkmale.ram(text), soll, text)

    def test_ssd_nur_uebliche_groessen(self):
        """Absicherung (Nachfrage des Nutzers 22.12.2026): Was keine übliche SSD-Größe ist, wird nicht übernommen."""
        for text, soll in (("PC Gaming i5 12400F, 32GB DDR4,1TB M.2 SSD,VGA 12GB", "1 TB"), ("i5, 16GB DDR4-3200,1TB SSD", "1 TB"),
                           ("Server 1,92TB SSD", "1,92 TB"), ("PC i5 16GB SSD 5TB", ""), ("PC i5 16GB SSD 512GB", "512 GB"), ("SSD SN5000 NVMe", ""), ("SSD 2280 NVMe", ""),
                           ("SSD 2280GB", "")):
            self.assertEqual(merkmale.ssd(text), soll, text)


class Basis(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.st = Steuersatz.objects.create(bezeichnung="19", prozent=D("19"))
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        self.notebook = Kategorie.objects.create(name="Notebook", online=True)
        self.nb15 = Kategorie.objects.create(name="Notebook 15-16\"", eltern=self.notebook, online=True)
        self.maus = Kategorie.objects.create(name="Mäuse", online=True)
        self.shop.filter_kategorien.add(self.notebook)
        self.a = Artikel.objects.create(nummer="N1", bezeichnung="Notebook Lenovo 15,6\" V15 i5 13420H/8GB/512GB SSD/ Win11 Pro",
                                        steuersatz=self.st, vk1=D("500"), online=True, kategorie=self.nb15)

    def senden(self, **kw):
        c = FakeClient(self.shop, produkte={"N1": "prod-1"})
        return services.artikeldaten_senden(self.shop, c, **kw), c


class ArtikeldatenMerkmaleTest(Basis):
    def test_notebook_in_unterkategorie_bekommt_eigenschaften(self):
        erg, c = self.senden()
        self.assertEqual(erg["aktualisiert"], 1)
        props = c.gesendet[0]["properties"]
        self.assertEqual(len(props), 6)  # CPU, RAM, SSD, OS, Office, Display (Grafik nicht genannt)
        gruppen = {g["name"]: g for g in c.eigenschaften}
        self.assertEqual(set(gruppen), {"Prozessor", "Arbeitsspeicher", "SSD", "Betriebssystem", "Office", "Displaygröße"})
        self.assertTrue(all(g["filterable"] for g in gruppen.values()))
        self.assertEqual(gruppen["Arbeitsspeicher"]["options"], [{"id": merkmale.option_id(self.shop, "ram", "8 GB"), "name": "8 GB", "position": 8}])
        self.assertEqual(gruppen["Arbeitsspeicher"]["sortingType"], "position")
        self.assertEqual(sorted(ShopArtikel.objects.get().merkmal_ids), sorted(p["id"] for p in props))
        # zweiter Lauf: nichts Neues
        erg, c = self.senden()
        self.assertEqual(erg["unveraendert"], 1)
        self.assertFalse(getattr(c, "eigenschaften", []))

    def test_geaenderter_wert_ersetzt_die_alte_option(self):
        self.senden()
        self.a.bezeichnung = self.a.bezeichnung.replace("8GB", "16GB")
        self.a.save()
        erg, c = self.senden()
        self.assertEqual(erg["aktualisiert"], 1)
        self.assertEqual(c.eigenschaft_weg, [merkmale.option_id(self.shop, "ram", "8 GB")])
        self.assertIn({"id": merkmale.option_id(self.shop, "ram", "16 GB")}, c.gesendet[0]["properties"])

    def test_ausserhalb_der_kategorien_keine_eigenschaften_und_entfernen(self):
        self.senden()
        self.shop.filter_kategorien.clear()
        erg, c = self.senden()
        self.assertEqual(erg["aktualisiert"], 1)
        self.assertNotIn("properties", c.gesendet[0])
        self.assertEqual(len(c.eigenschaft_weg), 6)
        self.assertEqual(ShopArtikel.objects.get().merkmal_ids, [])
        self.assertEqual(self.senden()[0]["unveraendert"], 1)

    def test_weitere_kategorie_zaehlt_und_andere_artikel_bleiben_ohne(self):
        self.a.kategorie = self.maus
        self.a.save()
        b = Artikel.objects.create(nummer="M1", bezeichnung="Maus 16GB", steuersatz=self.st, vk1=D("10"), online=True, kategorie=self.maus)
        c = FakeClient(self.shop, produkte={"N1": "prod-1", "M1": "prod-2"})
        services.artikeldaten_senden(self.shop, c)
        self.assertFalse(any("properties" in e for e in c.gesendet))
        self.a.weitere_kategorien.add(self.nb15)
        c = FakeClient(self.shop, produkte={"N1": "prod-1", "M1": "prod-2"})
        services.artikeldaten_senden(self.shop, c)
        self.assertEqual([e["id"] for e in c.gesendet if "properties" in e], ["prod-1"])
        self.assertEqual(ShopArtikel.objects.get(artikel=b).merkmal_ids, [])

    def test_migration_setzt_vorgabe(self):
        pc = Kategorie.objects.create(name="PC-Systeme")
        self.shop.filter_kategorien.clear()
        import_module("apps.shop.migrations.0014_filtermerkmale").vorgabe(django_apps, None)
        self.assertEqual(set(self.shop.filter_kategorien.all()), {self.notebook, pc})


class SystemMerkmaleTest(SystemBasis):
    def test_pc_system_aus_den_teilen(self):
        self.grundausstattung()  # Ryzen 5 8600G, 2 × 16GB DDR5, ohne Grafikkarte und Windows
        self.zusammen()
        g = self.v.artikel
        self.assertEqual({k: v[0] for k, v in merkmale.fuer_artikel(g).items()}, {
            "cpu": "AMD Ryzen 5", "ram": "32 GB", "grafik": "Onboard-Grafik", "os": "ohne Betriebssystem", "office": "ohne Office"})

    def test_pc_system_mit_grafikkarte_ssd_und_windows(self):
        self.grundausstattung()
        self.platz(Systemplatz.Art.SSD, "SSD")
        self.platz(Systemplatz.Art.GPU, "Grafik")
        self.p("Kingston NV3 1TB M.2 PCIe", "SSD", "60")
        self.p("MSI GeForce RTX 5060 Ventus 8GB", "Grafik", "300")
        windows = Artikel.objects.create(nummer="W11", typ="A", bezeichnung="Microsoft Windows 11 Pro 64bit", steuersatz=self.st, vk1=D("120"))
        Systemplatz.objects.create(vorlage=self.v, art=Systemplatz.Art.OS, artikel=windows, reihenfolge=20)
        self.zusammen()
        w = {k: v[0] for k, v in merkmale.fuer_artikel(self.v.artikel).items()}
        self.assertEqual((w["ssd"], w["grafik"], w["os"], w["office"]), ("1 TB", "RTX 5060", "Windows 11 Pro", "ohne Office"))


class KatalogMerkmaleTest(KatalogBasis):
    def setUp(self):
        super().setUp()
        self.regel.lieferanten_kategorien = "Notebook"
        self.regel.save()
        self.p("1", "NB1", kategorie="Notebook", bezeichnung="HP 250 G10 17,3\" Celeron N100 8GB 256GB nOS")

    def test_neuer_katalogartikel_mit_merkmalen_nur_im_bereich(self):
        erg, c = self.senden()
        self.assertEqual(erg["neu"], 1)
        self.assertNotIn("properties", c.gesendet[0])
        KatalogArtikel.objects.all().delete()
        self.shop.filter_kategorien.add(self.kat)
        erg, c = self.senden()
        self.assertEqual(len(c.gesendet[0]["properties"]), 6)
        self.assertEqual(len(KatalogArtikel.objects.get().merkmal_ids), 6)

    def test_vorhandener_katalogartikel_bekommt_merkmale_nachgereicht(self):
        erg, c = self.senden()
        self.shop.filter_kategorien.add(self.kat)
        erg, c = self.senden(client=c)
        self.assertEqual(erg["aktualisiert"], 1)
        self.assertEqual(len(c.gesendet[-1]["properties"]), 6)
        erg, c = self.senden(client=c)
        self.assertEqual(erg["unveraendert"], 1)
        self.shop.filter_kategorien.clear()
        erg, c = self.senden(client=c)
        self.assertEqual((erg["aktualisiert"], len(c.eigenschaft_weg)), (1, 6))
