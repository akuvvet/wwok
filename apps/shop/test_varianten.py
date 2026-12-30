"""PC-Systeme mit wählbarem Gehäuse als Shopware-Varianten (Entscheidung des Nutzers 17.12.2026, Version 0.62.23)."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError

from apps.stammdaten import systeme
from apps.stammdaten.admin import WahllisteForm
from apps.stammdaten.models import Artikel, Systemplatz, Wahlliste
from apps.stammdaten.test_systeme import SystemBasis
from apps.verkauf.models import Beleg

from . import services, varianten
from .models import Shop, ShopArtikel, ShopVariante
from .tests import FakeClient, bestellung


class VariantenClient(FakeClient):
    def api(self, methode, pfad, daten=None, kopf=None):
        self.sync = getattr(self, "sync", []) + [daten]
        return {}


class GehaeuseauswahlBasis(SystemBasis):
    def setUp(self):
        super().setUp()
        self.grundausstattung()  # Standardgehäuse g1: EK 40, Bestand 10; CPU 150; RAM 2 × 45 (Bestand 10 → 5 Systeme)
        self.zusammen()
        self.g = self.v.artikel
        self.g.refresh_from_db()  # 280 EK + 10 % + Montage 50 = 358
        self.billig = self.gehaeuseartikel("G-BILLIG", "Gehäuse Mini", "30")  # günstiger als der Standard: kein Abschlag
        self.teuer = self.gehaeuseartikel("G-TEUER", "Gehäuse Glas RGB", "60", bestand=7)
        self.leer = self.gehaeuseartikel("G-LEER", "Gehäuse Leer", "80", bestand=2)  # unter Mindestbestand 5: nicht lieferbar
        self.liste = Wahlliste.objects.create(name="Gehäuse ATX")
        self.liste.artikel.set([self.billig, self.teuer, self.leer])
        self.gehaeuse.wahlliste = self.liste
        self.gehaeuse.save()

    def gehaeuseartikel(self, nummer, name, ek, bestand=10):
        a = Artikel.objects.create(nummer=nummer, typ="A", bezeichnung=name, steuersatz=self.st)
        p = self.p(f"{name}, ATX", "PC > Gehäuse", ek, bestand=bestand)
        p.artikel = a
        p.save()
        return a


class VariantenBerechnenTest(GehaeuseauswahlBasis):
    def test_standard_und_nur_teurere_mit_aufpreis(self):
        liste = systeme.varianten(self.g)
        self.assertEqual([v["schluessel"] for v in liste], ["S", str(self.teuer.pk)])
        std, teuer = liste
        self.assertEqual((std["aufpreis"], std["bestand"], std["name"]), (D("0"), D("5"), "Gehäuse Midi Schwarz"))
        # EK 280 → 300 (Gehäuse 60 statt 40): 330 + 50 = 380 statt 358 → Aufpreis 22 €
        self.assertEqual((teuer["aufpreis"], teuer["bestand"], teuer["gehaeuse"]), (D("22.00"), D("5"), self.teuer))

    def test_aufpreis_je_preisstufe_mit_eigenem_aufschlag(self):
        self.v.aufschlag_vk2 = D("50")  # EK 20 € mehr: Regel 10 % = 22 €, VK2 mit eigenem Aufschlag 50 % = 30 €
        self.v.save()
        self.zusammen()
        teuer = systeme.varianten(self.g)[1]
        self.assertEqual((teuer["aufpreis"], teuer["aufpreise"]), (D("22.00"), {1: D("22.00"), 2: D("30.00"), 3: D("22.00")}))

    def test_bestand_mit_gewaehltem_gehaeuse(self):
        self.teuer.preislisteneintraege.update(bestand=6)
        self.ram_p = self.g.komponenten.get(platz=self.ram).preislistenartikel
        self.ram_p.bestand = 40  # RAM reicht jetzt für 20 Systeme
        self.ram_p.save()
        std, teuer = systeme.varianten(self.g)
        self.assertEqual((std["bestand"], teuer["bestand"]), (D("10"), D("6")))

    def test_ohne_auswahl_keine_varianten(self):
        self.gehaeuse.wahlliste = None
        self.gehaeuse.save()
        self.assertEqual(systeme.varianten(self.g), [])

    def test_eigener_gehaeuseartikel_ohne_lieferant_mit_lagerbestand(self):
        from apps.lager.models import Bewegungsart
        from apps.lager.services import buche_manuell
        eigen = Artikel.objects.create(nummer="G-EIGEN", typ="A", bezeichnung="Gehäuse aus dem Lager", steuersatz=self.st, ek_manuell=D("50"))
        self.liste.artikel.add(eigen)
        self.assertNotIn(str(eigen.pk), [v["schluessel"] for v in systeme.varianten(self.g, self.m)])  # ohne Bestand nicht wählbar
        buche_manuell(self.m, eigen, Bewegungsart.ANFANGSBESTAND, D("3"), ek=D("50"))
        v = next(v for v in systeme.varianten(self.g, self.m) if v["gehaeuse"] == eigen)
        # EK 280 → 290 (50 statt 40): 319 + 50 = 369 → Aufpreis 11 €; Bestand: 3 eigene Gehäuse
        self.assertEqual((v["aufpreis"], v["bestand"], v["listung"]), (D("11.00"), D("3"), None))
        self.assertEqual(systeme.gehaeuse_tausch(self.g, eigen), {self.g.komponenten.get(platz=self.gehaeuse).pk: eigen})

    def test_eigener_artikel_als_standard_aufpreis_ist_der_vk_unterschied(self):
        from apps.lager.models import Bewegungsart
        from apps.lager.services import buche_manuell
        std = Artikel.objects.create(nummer="23722", typ="A", bezeichnung="Gehäuse AZZA Noir", steuersatz=self.st, vk1=D("20"), ek_manuell=D("15"))
        schoen = Artikel.objects.create(nummer="23800", typ="A", bezeichnung="Gehäuse Glas", steuersatz=self.st, vk1=D("40"), ek_manuell=D("30"))
        self.gehaeuse.artikel = std  # Standard: eigener Artikel statt Preislistenartikel
        self.gehaeuse.save()
        self.zusammen()
        self.liste.artikel.add(std, schoen)
        buche_manuell(self.m, schoen, Bewegungsart.ANFANGSBESTAND, D("4"), ek=D("30"))
        liste = systeme.varianten(self.g, self.m)
        self.assertEqual((liste[0]["name"], liste[0]["bestand"]), ("Gehäuse AZZA Noir", D("5")))  # Standard begrenzt den Bestand nicht
        self.assertNotIn(str(std.pk), [v["schluessel"] for v in liste])
        v = next(v for v in liste if v["gehaeuse"] == schoen)
        self.assertEqual((v["aufpreis"], v["bestand"]), (D("20.00"), D("4")))  # 40 € statt 20 € VK
        self.assertEqual(systeme.gehaeuse_tausch(self.g, schoen), {self.g.komponenten.get(platz=self.gehaeuse).pk: schoen})

    def test_hoechstens_sechs_und_nur_beim_gehaeuse(self):
        sieben = [Artikel.objects.create(nummer=f"X{i}", typ="A", bezeichnung=f"G{i}", steuersatz=self.st) for i in range(7)]
        form = WahllisteForm(data={"name": "Zu viele", "artikel": [a.pk for a in sieben]})
        self.assertFalse(form.is_valid())
        self.assertIn("Höchstens 6", str(form.errors))
        self.cpu.wahlliste = self.liste
        with self.assertRaises(ValidationError):
            self.cpu.clean()


class VariantenShopTest(GehaeuseauswahlBasis):
    def setUp(self):
        super().setUp()
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc", bestand_puffer=1)
        self.kat.online = True  # sonst ist das System nicht im Shop sichtbar
        self.kat.save()
        self.client_ = VariantenClient(self.shop, produkte={self.g.nummer: "eltern1"})

    def senden(self):
        return varianten.senden(self.shop, self.client_, self.g, "eltern1")

    def test_legt_varianten_unter_dem_system_an(self):
        self.assertEqual(self.senden(), 2)
        kinder = {k["productNumber"]: k for k in self.client_.gesendet}
        std, teuer = kinder[f"{self.g.nummer}-S"], kinder[f"{self.g.nummer}-G{self.teuer.nummer}"]
        self.assertEqual((std["parentId"], std["stock"], std["price"][0]["net"]), ("eltern1", 4, 358.0))  # 5 − Puffer 1
        self.assertEqual((teuer["stock"], teuer["price"][0]["net"], teuer["price"][0]["gross"]), (4, 380.0, 452.2))
        gruppe = self.client_.sync[0]["eigenschaft"]["payload"][0]
        self.assertEqual((gruppe["name"], sorted(o["name"] for o in gruppe["options"])), ("Gehäuse", ["Gehäuse Glas RGB", "Gehäuse Midi Schwarz"]))
        self.assertEqual(len(self.client_.sync[0]["konfig"]["payload"]), 2)
        self.assertEqual(ShopVariante.objects.filter(shop=self.shop, artikel=self.g).count(), 2)
        # unverändert: nichts senden
        self.client_.gesendet = []
        self.assertEqual(self.senden(), 0)
        self.assertEqual(self.client_.gesendet, [])

    def test_auswahl_entfaellt_varianten_werden_entfernt(self):
        self.senden()
        self.gehaeuse.wahlliste = None
        self.gehaeuse.save()
        self.assertEqual(self.senden(), 2)
        weg = self.client_.sync[-1]["varianten-weg"]["payload"]
        self.assertEqual(len(weg), 2)
        self.assertFalse(ShopVariante.objects.exists())

    def test_bestellung_der_variante_tauscht_das_gehaeuse(self):
        self.senden()
        nr = f"{self.g.nummer}-G{self.teuer.nummer}"
        b = bestellung(produkt=nr, menge=1)
        b["lineItems"][0].update({"label": self.g.bezeichnung, "unitPrice": 452.2})
        sb = services.bestellung_importieren(self.shop, b)
        kopf = sb.beleg.positionen.get(gruppe__isnull=True, artikel=self.g)
        self.assertEqual((kopf.einzelpreis, kopf.zusatztext), (D("380.00"), "Gehäuse: Gehäuse Glas RGB"))
        unter = sb.beleg.positionen.filter(gruppe=kopf)
        self.assertTrue(unter.filter(artikel=self.teuer).exists())
        self.assertFalse(unter.filter(preisliste_artikel=self.g1).exists())
        self.assertIn(f"mit Gehäuse {self.teuer.nummer}", sb.hinweis)

    def test_bestellung_des_standards_behaelt_das_gehaeuse(self):
        self.senden()
        b = bestellung(produkt=f"{self.g.nummer}-S", menge=1)
        sb = services.bestellung_importieren(self.shop, b)
        kopf = sb.beleg.positionen.get(gruppe__isnull=True, artikel=self.g)
        self.assertTrue(sb.beleg.positionen.filter(gruppe=kopf, preisliste_artikel=self.g1).exists())
        self.assertEqual(Beleg.objects.count(), 1)

    def test_artikeldaten_senden_nimmt_die_varianten_mit(self):
        ShopArtikel.objects.create(shop=self.shop, artikel=self.g, produkt_id="eltern1")
        e = services.artikeldaten_senden(self.shop, self.client_)
        self.assertEqual(e.get("varianten"), 2, e)
        self.assertTrue(any(k.get("parentId") == "eltern1" for k in self.client_.gesendet))

    def test_abgleich_meldet_geaenderten_variantenbestand(self):
        self.senden()
        self.teuer.preislisteneintraege.update(bestand=5)  # Gehäuse Glas RGB: nur noch 5 → mit Puffer 4, RAM bleibt 5 → unverändert
        self.g1.bestand = 6
        self.g1.save()  # Standard bleibt bei 5 (RAM)
        self.client_.gesendet = []
        services.abgleichen(self.shop, self.client_)
        self.assertFalse(any(k.get("parentId") for k in self.client_.gesendet))
        self.teuer.preislisteneintraege.update(bestand=5, ek=D("70"))  # Preis ändert sich → Variante neu senden
        services.abgleichen(self.shop, self.client_)
        teuer = [k for k in self.client_.gesendet if k.get("productNumber", "").endswith(f"-G{self.teuer.nummer}")]
        self.assertEqual(teuer[-1]["price"][0]["net"], 391.0)  # EK 310: 341 + 50


class ZuweisenAktionTest(GehaeuseauswahlBasis):
    def test_aktion_weist_mehreren_vorlagen_zu_und_entfernt(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from apps.stammdaten.models import Systemvorlage
        self.gehaeuse.wahlliste = None
        self.gehaeuse.save()
        ohne_gehaeuse = Systemvorlage.objects.create(name="Ohne Gehäuse", kategorie=self.kat)
        admin = get_user_model().objects.create_superuser("chef", "chef@example.test", "x")
        self.client.force_login(admin)
        url = reverse("admin:stammdaten_systemvorlage_changelist")
        seite = self.client.get(url).content.decode()
        self.assertIn("Gehäuseauswahl „Gehäuse ATX“ zuweisen", seite)
        r = self.client.post(url, {"action": f"wahlliste_{self.liste.pk}", "_selected_action": [self.v.pk, ohne_gehaeuse.pk]}, follow=True)
        self.gehaeuse.refresh_from_db()
        self.assertEqual(self.gehaeuse.wahlliste, self.liste)
        self.assertContains(r, "bei 1 Vorlage(n) eingetragen")
        self.assertContains(r, "1 Vorlage(n) ohne Platz Gehäuse übersprungen")
        self.client.post(url, {"action": "wahlliste_entfernen", "_selected_action": [self.v.pk]})
        self.gehaeuse.refresh_from_db()
        self.assertIsNone(self.gehaeuse.wahlliste)


class KatalogNummerKonfliktTest(GehaeuseauswahlBasis):
    """Katalogprodukt mit derselben Nummer wie ein eigener Artikel (Kosatec 25021 = PC-System 25021, Meldung 18.12.2026)."""

    def setUp(self):
        super().setUp()
        from .models import KatalogArtikel
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        self.kat.online = True
        self.kat.save()
        KatalogArtikel.objects.create(shop=self.shop, nummer=self.g.nummer, produkt_id="kat1")
        ShopArtikel.objects.create(shop=self.shop, artikel=self.g, produkt_id="kat1")  # WaWOK hatte das Katalogprodukt übernommen
        self.client_ = VariantenClient(self.shop, produkte={self.g.nummer: "kat1"})

    def test_artikeldaten_loescht_katalogprodukt_und_legt_neu_an(self):
        from .models import KatalogArtikel
        e = services.artikeldaten_senden(self.shop, self.client_)
        self.assertEqual(e["katalog_ersetzt"], [self.g.nummer], e)
        self.assertIn(None, self.client_.sync)  # DELETE /api/product/kat1 (ohne Inhalt)
        self.assertFalse(KatalogArtikel.objects.exists())
        neu = ShopArtikel.objects.get(shop=self.shop, artikel=self.g)
        self.assertEqual(neu.produkt_id, services.feste_id(self.shop, "produkt", self.g.pk))
        self.assertTrue(any(p.get("productNumber") == self.g.nummer and p["id"] == neu.produkt_id for p in self.client_.gesendet))
        self.assertIn("Katalogprodukt mit gleicher Nummer", services.artikeldaten_meldung(e))

    def test_abgleich_schreibt_nicht_ins_katalogprodukt(self):
        services.abgleichen(self.shop, self.client_)
        self.assertFalse(any(p.get("id") == "kat1" or p.get("parentId") == "kat1" for p in self.client_.gesendet))

    def test_standardvariante_bekommt_das_standardgehaeuse_als_bild(self):
        eigen = Artikel.objects.create(nummer="23722", typ="A", bezeichnung="Gehäuse AZZA Noir", steuersatz=self.st, vk1=D("20"))
        self.gehaeuse.artikel = eigen
        self.gehaeuse.save()
        self.zusammen()
        std = systeme.varianten(self.g)[0]
        self.assertEqual((std["schluessel"], std["bild_artikel"]), ("S", eigen))
