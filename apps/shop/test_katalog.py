"""Katalogartikel aus Preislisten (Typ P) im Shop: Auswahl, Preis, Abgleich, Icecat, Bestellimport."""
from datetime import timedelta
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.einkauf import preislisten
from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Kategorie, Lieferant, PreisVorgabe, Preislistenartikel, Steuersatz

from . import icecat, katalog, services
from .models import KatalogArtikel, KatalogRegel, Produktdaten, Shop
from .tests import FakeClient, bestellung


class KatalogClient(FakeClient):
    """Merkt sich angelegte Produkte wie ein echter Shop: Beim nächsten Lauf sind sie über die Nummer zu finden."""

    def produkte_aktualisieren(self, payload):
        super().produkte_aktualisieren(payload)
        for p in payload:
            if p.get("productNumber"):
                self.produkte[p["productNumber"]] = p["id"]


ICECAT_ANTWORT = {"data": {
    "GeneralInfo": {"Title": "Lenovo Maus USB", "Description": {"LongDesc": "Gute Maus<br>für <b>alle</b><script>alert(1)</script>"}},
    "Image": {"HighPic": "https://images.icecat.biz/img/a.jpg"},
    "Gallery": [{"No": "2", "Pic": "https://images.icecat.biz/img/c.jpg"}, {"No": "1", "Pic": "https://images.icecat.biz/img/a.jpg"}],
    "FeaturesGroups": [{"Features": [{"Feature": {"Name": {"Value": "DPI"}}, "PresentationValue": "1600 <x>"}]}]}}


def mit_icecat(antwort=ICECAT_ANTWORT):
    """Icecat ohne Netz: Abfrage und Bilder aus dem Speicher."""
    abfrage = mock.Mock(return_value=antwort)
    patch = mock.patch.multiple(icecat, _abfrage=abfrage, bild_laden=mock.Mock(return_value=("jpg", b"bild")))
    patch.abfrage = abfrage
    return patch


class Basis(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.st = Steuersatz.objects.get_or_create(nummer=1, defaults={"bezeichnung": "19", "prozent": D("19")})[0]
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        self.lf = Lieferant.objects.create(nummer="L1", name1="API GmbH", kurzname="API")
        self.kat = Kategorie.objects.create(name="Mäuse", online=True)
        self.regel = KatalogRegel.objects.create(shop=self.shop, name="Mäuse", lieferant=self.lf, lieferanten_kategorien="Maus\nMouse",
                                                 ausschluss="B-Ware", aufschlag=D("20"), kategorie=self.kat)

    def p(self, bnr, hnr, ek="10", bestand=10, kategorie="Eingabe > Maus", hersteller="Lenovo", bezeichnung="Maus", lieferant=None, **kw):
        return Preislistenartikel.objects.create(lieferant=lieferant or self.lf, bestellnummer=bnr, herstellernummer=hnr, ek=D(ek),
                                                 bestand=bestand, kategorie=kategorie, hersteller=hersteller, bezeichnung=bezeichnung, **kw)

    def senden(self, client=None, **kw):
        client = client or KatalogClient(self.shop)
        with mit_icecat():
            return katalog.katalog_abgleichen(self.shop, client, **kw), client


class PreisTest(Basis):
    def test_aufschlag_mindest_rohertrag_und_rundung(self):
        self.assertEqual(katalog.katalogpreis(self.regel, D("100"), None), D("120.00"))
        vorgabe = PreisVorgabe.objects.create(mindest_rohertrag=D("3"), rundung_99=True)
        self.assertEqual(katalog.katalogpreis(self.regel, D("1.04"), vorgabe), D("4.99"))  # mindestens EK + 3 €, dann ,99
        self.regel.mindest_rohertrag = D("10")  # eigener Mindest-Rohertrag der Regel geht vor
        self.assertEqual(katalog.katalogpreis(self.regel, D("1.04"), vorgabe), D("11.99"))


class AuswahlTest(Basis):
    def test_filter_der_regel(self):
        self.p("1", "M1")
        self.p("2", "M2", kategorie="Monitore")  # andere Kategorie
        self.p("3", "M3", bestand=4)  # unter Mindestbestand 5
        self.p("4", "M4", bezeichnung="Maus B-Ware")  # Ausschluss-Stichwort
        self.p("5", "M5", kategorie="PC Mouse", ek="0")  # ohne EK
        self.p("6", "", kategorie="Maus")  # ohne Herstellernummer
        self.p("7", "M7", kategorie="Gaming-Mouse", ek="80")
        self.assertEqual(sorted(katalog.treffer(self.regel).values_list("herstellernummer", flat=True)), ["M1", "M7"])
        self.regel.ek_max = D("50")
        self.regel.hersteller = "lenovo"
        self.assertEqual(list(katalog.treffer(self.regel).values_list("herstellernummer", flat=True)), ["M1"])

    def test_einschluss_stichwoerter(self):
        self.regel.lieferanten_kategorien = ""
        self.regel.einschluss = "Ryzen 5\nDDR4 + 16GB"
        self.p("1", "R5", bezeichnung="AMD Ryzen 5 7600 Box")
        self.p("2", "R7", bezeichnung="AMD Ryzen 7 7700X Box")
        self.p("3", "D1", bezeichnung="Corsair Vengeance 16GB DDR4-3200")  # Reihenfolge egal
        self.p("4", "D2", bezeichnung="Corsair Vengeance 16GB DDR5-6000")  # DDR5: nicht alle Teile
        self.assertEqual(sorted(katalog.treffer(self.regel).values_list("herstellernummer", flat=True)), ["D1", "R5"])
        self.regel.einschluss = " + \n"  # nur Trennzeichen: wie leer
        self.assertEqual(katalog.treffer(self.regel).count(), 4)

    def test_hersteller_tolerant(self):
        self.regel.lieferanten_kategorien = ""
        self.p("1", "A", hersteller="G.Skill")
        self.p("2", "B", hersteller="GSKILL")
        self.p("3", "C", hersteller="Innovation IT")
        self.p("4", "D", hersteller="Corsair")
        self.p("5", "E", hersteller="Kingston")
        self.p("6", "F", hersteller="Intenso")
        self.regel.hersteller = "gskill\nInnovation\nCORSAIR"
        self.assertEqual(sorted(katalog.treffer(self.regel).values_list("herstellernummer", flat=True)), ["A", "B", "C", "D"])

    def test_herstellernamen_einmal_je_lieferant(self):
        # Fehler 23.12.2026: Die Standardsortierung kam ins DISTINCT, jede Regel lud die ganze Preisliste (Seite brach nach 30 s ab)
        for i in range(5):
            self.p(str(i), f"H{i}", bezeichnung=f"Maus {i}")
        self.assertEqual(katalog.hersteller_namen(self.lf.pk), ["Lenovo"])
        self.regel.hersteller = "lenovo"
        self.regel.save()
        KatalogRegel.objects.create(shop=self.shop, name="Zweite", lieferant=self.lf, hersteller="lenovo", aufschlag=D("20"), kategorie=self.kat)
        with mock.patch.object(katalog, "hersteller_namen", wraps=katalog.hersteller_namen) as namen, self.assertNumQueries(5):
            zeilen = katalog.regel_stand(self.shop)  # online, Regeln, Hersteller (nur einmal), 2 × zählen
        self.assertEqual(namen.call_count, 2)
        self.assertEqual([z["treffer"] for z in zeilen], [5, 5])

    def test_befehl_cpu_ram_regeln_ohne_doppelte(self):
        from io import StringIO

        from django.core.management import call_command
        from apps.shop.management.commands.katalogregeln_cpu_ram import KAT
        kos = Lieferant.objects.create(nummer="L2", name1="Kosatec", kurzname="KOS")
        kat = {s: Kategorie.objects.create(name=f"K-{s}", nummer=n, online=True) for s, n in KAT.items()}
        self.p("1", "100-100001015BOX", ek="180", kategorie="Komponenten > CPU", hersteller="AMD", bezeichnung="AMD Ryzen 5 7600X Box")
        self.p("K1", "100-100001015BOX", ek="175", kategorie="Prozessoren", hersteller="AMD", bezeichnung="AMD Ryzen 5 7600X", lieferant=kos)
        self.p("6", "100-100000065BOX", ek="120", kategorie="Komponenten > CPU", hersteller="AMD", bezeichnung="AMD Ryzen 5 5600X AM4 Box")
        self.p("2", "BX8071514600KF", ek="200", kategorie="Komponenten > CPU", hersteller="Intel", bezeichnung="Intel Core i5-14600KF")
        self.p("7", "BX8070811400F", ek="100", kategorie="Komponenten > CPU", hersteller="Intel", bezeichnung="Intel Core i5 11400F")
        self.p("8", "CMSX16GX5M1A4800C40", ek="200", kategorie="Komponenten > Speicher", hersteller="Corsair",
               bezeichnung="Corsair Vengeance SO-DIMM 16GB DDR5")  # Notebook-RAM: eigene Kategorie
        self.p("3", "CMK32GX5M2B6000C30", ek="400", kategorie="Komponenten > Speicher", hersteller="Corsair",
               bezeichnung="Corsair Vengeance 32GB (2x16GB) DDR5-6000")
        self.p("4", "KF560C30BBK2-32", ek="390", kategorie="Komponenten > Speicher", hersteller="Kingston FURY",
               bezeichnung="Kingston FURY Beast 32GB Kit (2x16GB) DDR5")
        self.p("5", "NB16", ek="400", kategorie="Komponenten > Speicher", hersteller="Intenso", bezeichnung="Intenso 32GB DDR5")
        aufruf = ["katalogregeln_cpu_ram", "--shop", str(self.shop.pk), "--lieferant", "API", "--lieferant", "KOS"]
        call_command(*aufruf, stdout=StringIO())
        self.assertEqual(KatalogRegel.objects.count(), 1)  # Vorschau legt nichts an
        call_command(*aufruf, "--anlegen", stdout=StringIO())
        call_command(*aufruf, "--anlegen", stdout=StringIO())  # zweimal: keine doppelten Regeln
        self.assertEqual(KatalogRegel.objects.count(), 1 + 2 * 18)
        r16 = KatalogRegel.objects.get(name="DDR5 16GB (API)")
        self.assertFalse(katalog.treffer(r16).exists())  # 32GB-Kit aus 2x16GB und SO-DIMM sind keine 16-GB-Desktop-Artikel
        soll = katalog.gewuenscht(self.shop)
        self.assertEqual(sorted(soll), ["100-100000065box", "100-100001015box", "bx8070811400f", "bx8071514600kf",
                                        "cmk32gx5m2b6000c30", "kf560c30bbk2-32"])
        e, regel = soll["100-100001015box"]  # bei API und Kosatec gelistet: einmal, günstigster EK
        self.assertEqual((e.ek, regel.name, regel.kategorie), (D("175"), "CPU AMD Ryzen 5 AM5 (KOS)", kat["AM5"]))
        self.assertEqual(soll["100-100000065box"][1].kategorie, kat["AM4"])
        self.assertEqual(soll["bx8071514600kf"][1].kategorie, kat["1700"])
        self.assertEqual(soll["bx8070811400f"][1].kategorie, kat["1200"])
        self.assertEqual(soll["kf560c30bbk2-32"][1].kategorie, kat["DDR5"])

    def test_befehl_kosatec_ram_ohne_kategorie_und_aktualisieren(self):
        from io import StringIO

        from django.core.management import call_command

        from apps.shop.management.commands.katalogregeln_cpu_ram import KAT
        kos = Lieferant.objects.create(nummer="L2", name1="Kosatec", kurzname="KOS")
        for s, n in KAT.items():
            Kategorie.objects.create(name=f"K-{s}", nummer=n, online=True)
        k = dict(kategorie="", lieferant=kos)
        self.p("1", "F5-5600J3636C16GX1-IS", ek="282", hersteller="G.Skill", bezeichnung="16 GB G.Skill DIMM DDR5-5600 Aegis 5", **k)
        self.p("2", "CMSX16GX5M1A5600C48", ek="248", hersteller="Corsair", bezeichnung="16GB SO DDR5 PC 5600 CL48 CORSAIR VENGEANCE", **k)
        self.p("3", "KSM56R46BD8-16", ek="250", hersteller="Kingston", bezeichnung="16GB Kingston DDR5 5600 ECC RDIMM", **k)
        self.p("4", "M386AAG40AM3", ek="290", hersteller="SAMSUNG", bezeichnung="16GB Samsung DDR5 DIMM", **k)  # Marke nicht gewünscht
        aufruf = ["katalogregeln_cpu_ram", "--shop", str(self.shop.pk), "--lieferant", "KOS"]
        call_command(*aufruf, "--anlegen", stdout=StringIO())
        r = KatalogRegel.objects.get(name="DDR5 16GB (KOS)")
        self.assertEqual(list(katalog.treffer(r).values_list("herstellernummer", flat=True)), ["F5-5600J3636C16GX1-IS"])
        # Regel mit altem Filter und von Hand geändertem Aufschlag: --aktualisieren setzt nur die Filter neu
        KatalogRegel.objects.filter(pk=r.pk).update(lieferanten_kategorien="Speicher", ausschluss="", aufschlag=D("12"))
        aus = StringIO()
        call_command(*aufruf, stdout=aus)
        self.assertIn("Filter neu", aus.getvalue())
        r.refresh_from_db()
        self.assertEqual(r.lieferanten_kategorien, "Speicher")  # Vorschau speichert nichts
        call_command(*aufruf, "--aktualisieren", stdout=StringIO())
        r.refresh_from_db()
        self.assertEqual((r.lieferanten_kategorien, r.aufschlag), ("", D("12")))
        self.assertIn("RDIMM", r.ausschluss)
        self.assertEqual(KatalogRegel.objects.filter(lieferant=kos).count(), 18)

    def test_guenstigster_ek_eigene_artikel_und_nummern_gehen_vor(self):
        lf2 = Lieferant.objects.create(nummer="L2", name1="Kosatec")
        KatalogRegel.objects.create(shop=self.shop, name="Kosatec", lieferant=lf2, aufschlag=D("20"), kategorie=self.kat)
        self.p("1", "M1", ek="12")
        billig = self.p("K1", "m1", ek="11", lieferant=lf2)
        self.p("2", "M2")
        Artikel.objects.create(nummer="900", bezeichnung="eigene Maus", herstellernummer="M2", steuersatz=self.st, online=True)
        self.p("3", "M3")
        Artikel.objects.create(nummer="900x", bezeichnung="offline", herstellernummer="M3", steuersatz=self.st)  # offline: Katalog bleibt
        self.p("4", "4711")
        Artikel.objects.create(nummer="4711", bezeichnung="Nummer belegt", steuersatz=self.st)
        soll = katalog.gewuenscht(self.shop)
        self.assertEqual(sorted(soll), ["m1", "m3"])
        self.assertEqual(soll["m1"][0].pk, billig.pk)

    def test_regel_aus_kategorie_offline_lieferant_gesperrt(self):
        self.p("1", "M1")
        self.kat.online = False
        self.kat.save()
        self.assertEqual(katalog.gewuenscht(self.shop), {})
        self.kat.online = True
        self.kat.save()
        self.lf.gesperrt = True
        self.lf.save()
        self.assertEqual(katalog.gewuenscht(self.shop), {})
        self.lf.gesperrt = False
        self.lf.save()
        self.regel.aktiv = False
        self.regel.save()
        self.assertEqual(katalog.gewuenscht(self.shop), {})


class AbgleichTest(Basis):
    def test_neuer_katalogartikel_wird_angelegt(self):
        self.p("1", "4Y50R20863", ek="10", bestand=12, ean="0193386090000")
        erg, client = self.senden()
        self.assertEqual(erg["neu"], 1)
        produkt = client.gesendet[0]
        self.assertEqual(produkt["productNumber"], "4Y50R20863")
        self.assertEqual(produkt["name"], "Lenovo Maus USB")
        self.assertEqual(produkt["stock"], 12)
        self.assertTrue(produkt["isCloseout"])
        self.assertEqual(produkt["price"][0]["net"], 12.0)
        self.assertEqual(produkt["price"][0]["gross"], 14.28)
        self.assertEqual(produkt["ean"], "0193386090000")
        self.assertEqual(len(produkt["media"]), 2)  # Hauptbild und zweites Galeriebild, keine Dopplung
        self.assertNotIn("<script", produkt["description"])
        self.assertIn("DPI", produkt["description"])
        ka = KatalogArtikel.objects.get()
        self.assertEqual((ka.nummer, ka.gemeldeter_bestand, ka.gemeldeter_preis, ka.regel), ("4Y50R20863", 12, D("14.28"), self.regel))

    def test_ohne_bild_nicht_anlegen_ausser_regel_erlaubt_es(self):
        self.p("1", "M1")
        client = KatalogClient(self.shop)
        with mit_icecat(None):
            erg = katalog.katalog_abgleichen(self.shop, client)
        self.assertEqual((erg["neu"], erg["ohne_bild"]), (0, 1))
        self.assertTrue(Produktdaten.objects.filter(gefunden=False).exists())
        self.regel.nur_mit_bild = False
        self.regel.save()
        with mit_icecat(None):
            erg = katalog.katalog_abgleichen(self.shop, client)
        self.assertEqual(erg["neu"], 1)
        self.assertEqual(client.gesendet[-1]["name"], "Maus")  # Bezeichnung aus der Preisliste

    def test_preis_und_bestand_folgen_der_preisliste(self):
        e = self.p("1", "M1", ek="10", bestand=10)
        _, client = self.senden()
        erg, _ = self.senden(client)
        self.assertEqual((erg["neu"], erg["unveraendert"]), (0, 1))
        e.ek, e.bestand = D("20"), 7
        e.save()
        erg, _ = self.senden(client)
        self.assertEqual(erg["aktualisiert"], 1)
        self.assertEqual(client.gesendet[-1]["stock"], 7)
        self.assertEqual(client.gesendet[-1]["price"][0]["net"], 24.0)

    def test_unter_mindestbestand_wird_abgeschaltet_und_kommt_wieder(self):
        e = self.p("1", "M1")
        _, client = self.senden()
        e.bestand = 2
        e.save()
        erg, _ = self.senden(client)
        self.assertEqual(erg["deaktiviert"], 1)
        self.assertEqual(client.gesendet[-1], {"id": KatalogArtikel.objects.get().produkt_id, "active": False})
        e.bestand = 9
        e.save()
        erg, _ = self.senden(client)
        self.assertEqual(erg["aktualisiert"], 1)
        self.assertTrue(client.gesendet[-1]["active"])
        self.assertTrue(KatalogArtikel.objects.get().im_shop_aktiv)

    def test_schutz_vor_massenabschaltung(self):
        for i in range(60):
            self.p(str(i), f"M{i}")
        _, client = self.senden()
        self.assertEqual(KatalogArtikel.objects.filter(im_shop_aktiv=True).count(), 60)
        Preislistenartikel.objects.update(bestand=0)  # z. B. kaputter Import
        erg, _ = self.senden(client)
        self.assertEqual(erg["deaktiviert"], 0)
        self.assertTrue(erg["fehler"])
        erg, _ = self.senden(client, alle=True)
        self.assertEqual(erg["deaktiviert"], 60)

    def test_nummern_mit_trennzeichen_bleiben_draussen(self):
        self.p("1", "M1|X")
        self.assertEqual(katalog.gewuenscht(self.shop), {})

    def test_shopfehler_beim_anlegen_wird_beim_naechsten_lauf_nachgeholt(self):
        self.p("1", "M1")
        client = KatalogClient(self.shop)
        with mock.patch.object(KatalogClient, "produkte_aktualisieren", side_effect=services.ShopFehler("Shop antwortet mit 500")):
            erg, _ = self.senden(client)
        self.assertEqual(erg["neu"], 0)
        self.assertEqual(len(erg["fehler"]), 1)
        erg, _ = self.senden(client)  # im Shop nicht vorhanden: neu angelegt
        self.assertEqual(erg["neu"], 1)
        self.assertEqual(KatalogArtikel.objects.count(), 1)

    def test_bestellte_zeile_ohne_bestand_wenn_lieferant_sie_streicht(self):
        from apps.stammdaten.models import Kunde
        from apps.verkauf.models import Beleg, Belegart, Position
        e = self.p("1", "M1", bestand=20)
        kunde = Kunde.objects.create(nummer="K1", name1="Max")
        beleg = Beleg.objects.create(mandant=self.m, art=Belegart.AUFTRAG, kunde=kunde)
        Position.objects.create(beleg=beleg, typ="P", preisliste_artikel=e, bezeichnung="Maus", menge=1, einzelpreis=D("12"), steuer_prozent=D("19"))
        preislisten.entfernen(self.lf, [e.bestellnummer], [e.pk])
        e.refresh_from_db()  # bleibt für die Bestellung, gilt aber nicht mehr als lieferbar
        self.assertEqual(e.bestand, 0)
        self.assertEqual(katalog.gewuenscht(self.shop), {})

    def test_nummer_im_shop_fremd_belegt(self):
        self.p("1", "M1")
        erg, client = self.senden(KatalogClient(self.shop, produkte={"M1": "fremd"}))
        self.assertEqual((erg["neu"], erg["belegt"]), (0, 1))
        self.assertFalse(KatalogArtikel.objects.exists())

    def test_eintrag_aus_preisliste_entfernt(self):
        e = self.p("1", "M1")
        _, client = self.senden()
        preislisten.entfernen(self.lf, [e.bestellnummer], [e.pk])  # ohne Fehler trotz Verweis
        self.assertIsNone(KatalogArtikel.objects.get().preislistenartikel)
        erg, _ = self.senden(client)
        self.assertEqual(erg["deaktiviert"], 1)


class BestellimportTest(Basis):
    def test_katalogartikel_kommt_als_p_position(self):
        e = self.p("API-1", "M1")
        KatalogArtikel.objects.create(shop=self.shop, nummer="M1", preislistenartikel=e, regel=self.regel, produkt_id="x")
        sb = services.bestellung_importieren(self.shop, bestellung(produkt="M1"))
        pos = sb.beleg.positionen.get(einzelpreis__gt=0)
        self.assertEqual((pos.typ, pos.preisliste_artikel, pos.artikel), ("P", e, None))
        self.assertIn("Katalogartikel M1: bei API bestellen", sb.hinweis)

    def test_schon_eingegangen_wird_eigener_artikel(self):
        a = Artikel.objects.create(nummer="555", bezeichnung="Maus", steuersatz=self.st)
        e = self.p("API-1", "M1", artikel=a)
        KatalogArtikel.objects.create(shop=self.shop, nummer="M1", preislistenartikel=e, regel=self.regel, produkt_id="x")
        sb = services.bestellung_importieren(self.shop, bestellung(produkt="M1"))
        pos = sb.beleg.positionen.get(einzelpreis__gt=0)
        self.assertEqual((pos.typ, pos.artikel), ("A", a))


class IcecatTest(Basis):
    def test_auswerten(self):
        werte = icecat.auswerten(ICECAT_ANTWORT)
        self.assertEqual(werte["titel"], "Lenovo Maus USB")
        self.assertEqual(werte["bilder"], ["https://images.icecat.biz/img/a.jpg", "https://images.icecat.biz/img/c.jpg"])
        self.assertNotIn("script", werte["beschreibung"])
        self.assertIn("<strong>Technische Daten</strong>", werte["beschreibung"])
        self.assertIn("1600 &lt;x&gt;", werte["beschreibung"])
        self.assertEqual(icecat.auswerten({}), {"titel": "", "beschreibung": "", "bilder": []})

    def test_merkt_sich_antworten(self):
        e = self.p("1", "M1")
        fake = mit_icecat()
        with fake:
            icecat.produktdaten(e)
            icecat.produktdaten(e)
            self.assertEqual(fake.abfrage.call_count, 1)
        fake = mit_icecat(None)
        with fake:
            Produktdaten.objects.all().delete()
            icecat.produktdaten(e)  # Hersteller + Nummer, dann ohne EAN keine zweite Frage
            icecat.produktdaten(e)
            self.assertEqual(fake.abfrage.call_count, 1)
            Produktdaten.objects.update(abgerufen_am=timezone.now() - timedelta(days=31))
            icecat.produktdaten(e)  # „nicht gefunden“ wird nach 30 Tagen erneut gefragt
            self.assertEqual(fake.abfrage.call_count, 2)

    def test_ean_als_ersatz(self):
        e = self.p("1", "M1", ean="4711000000001")
        with mock.patch.object(icecat, "_abfrage", side_effect=[None, ICECAT_ANTWORT]) as abfrage:
            self.assertTrue(icecat.produktdaten(e).gefunden)
        self.assertEqual(abfrage.call_args_list[1].args[0], {"GTIN": "4711000000001"})

    def test_bilder_nur_von_icecat(self):
        with self.assertRaises(icecat.IcecatFehler):
            icecat.bild_laden("https://example.test/a.jpg")
        with self.assertRaises(icecat.IcecatFehler):
            icecat.bild_laden("http://images.icecat.biz/a.jpg")

    def test_unlesbare_antwort_bricht_nicht_ab(self):
        e = self.p("1", "M1")
        with mock.patch.object(icecat, "_abfrage", return_value={"data": {"GeneralInfo": "kaputt", "Gallery": ["x"]}}):
            daten = icecat.produktdaten(e)
        self.assertFalse(daten.gefunden)
        self.assertEqual(daten.meldung, "Antwort von Icecat nicht lesbar")

    def test_weiterleitung_nur_zu_icecat(self):
        handler = icecat._NurIcecat()
        with self.assertRaises(icecat.IcecatFehler):
            handler.redirect_request(mock.Mock(), None, 302, "", {}, "http://127.0.0.1/geheim")
        with self.assertRaises(icecat.IcecatFehler):
            handler.redirect_request(mock.Mock(), None, 302, "", {}, "https://boese.example/icecat.biz.jpg")

    def test_icecat_nicht_erreichbar(self):
        self.p("1", "M1")
        client = KatalogClient(self.shop)
        with mock.patch.object(icecat, "_abfrage", side_effect=icecat.IcecatFehler("Icecat nicht erreichbar")):
            erg = katalog.katalog_abgleichen(self.shop, client)
        self.assertEqual((erg["neu"], erg["ohne_bild"]), (0, 1))
        self.assertIn("Icecat nicht erreichbar", erg["fehler"])
        self.assertFalse(Produktdaten.objects.exists())  # nichts gemerkt, der nächste Lauf fragt erneut


@override_settings(SECURE_SSL_REDIRECT=False)
class KatalogSeiteTest(Basis):
    def test_seite_und_knopf(self):
        self.p("1", "M1")
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        r = self.client.get(reverse("shop:katalog", args=[self.shop.pk]))
        self.assertContains(r, "Katalog senden")
        self.assertEqual(r.context["zeilen"][0]["treffer"], 1)
        with mock.patch("apps.shop.katalog.ShopwareClient", lambda s: KatalogClient(s)), mit_icecat():
            r = self.client.post(reverse("shop:katalog", args=[self.shop.pk]), follow=True)
        self.assertContains(r, "Katalog: 1 neu")

    def test_takt(self):
        self.assertFalse(katalog.katalog_faellig(self.shop))  # nur per Knopf
        self.shop.katalog_takt = 60
        self.assertTrue(katalog.katalog_faellig(self.shop))
        self.shop.letzter_katalogabgleich = timezone.now()
        self.assertFalse(katalog.katalog_faellig(self.shop))

    def test_regel_lieferant_und_kategorie_als_suchfeld(self):
        # Wunsch des Nutzers 05.12.2026: Lieferant und Kategorie im Shop zum Tippen und Suchen
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        r = self.client.get(reverse("admin:shop_shop_change", args=[self.shop.pk]))
        self.assertContains(r, 'data-suchauswahl="lieferant" id="id_katalogregeln-0-lieferant"')
        self.assertContains(r, 'data-suchauswahl="kategorie" aria-describedby="id_katalogregeln-0-kategorie_helptext"')
        self.assertContains(r, 'data-suche="API"')  # Kurzname des Lieferanten durchsuchbar
        self.assertContains(r, "window.wwokSuchauswahl = function")
        self.assertContains(r, "formset:added")  # auch bei „Weitere Katalogregel hinzufügen“

    def test_regeln_aufklappbar(self):
        # Wunsch des Nutzers 07.12.2026: Katalogregeln einzeln auf-/zuklappen, damit nicht viel gescrollt werden muss
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        r = self.client.get(reverse("admin:shop_shop_change", args=[self.shop.pk]))
        self.assertContains(r, "getElementById('katalogregeln-group')")
        self.assertContains(r, "Alle zuklappen")
        self.assertContains(r, ".inline-related.kr-zu > fieldset { display:none; }")
        self.assertContains(r, 'id="katalogregeln-group"')  # Gruppe, an der das Skript hängt

    def test_sichern_mit_vielen_regeln_und_komma_im_stichwort(self):
        # Meldung des Nutzers 23.12.2026: Sichern mit 15,6" schlug fehl; Ursache war die Grenze von 1000 Formularfeldern
        KatalogRegel.objects.bulk_create([
            KatalogRegel(shop=self.shop, name=f"R{i:02}", lieferant=self.regel.lieferant, aufschlag=D("10"), kategorie=self.kat) for i in range(69)])
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        url = reverse("admin:shop_shop_change", args=[self.shop.pk])
        r = self.client.get(url)
        formset = r.context["inline_admin_formsets"][0].formset
        daten = {"_save": "1"}
        for form in [r.context["adminform"].form, formset.management_form, *formset.forms]:
            for feld in form:
                wert = feld.value()
                if wert is True:
                    daten[feld.html_name] = "on"
                elif wert is not False:
                    daten[feld.html_name] = "" if wert is None else getattr(wert, "pk", wert)
        self.assertGreater(len(daten), 1000)
        stelle = next(f.prefix for f in formset.forms if f.instance.pk == self.regel.pk)
        daten[f"{stelle}-ausschluss"] = '15,6"\r\n15,4"'
        self.assertEqual(self.client.post(url, daten).status_code, 302)
        self.regel.refresh_from_db()
        self.assertEqual(self.regel.ausschluss_liste, ['15,6"', '15,4"'])
        self.p("1", "NB1", bezeichnung='Notebook 15,6" FHD')
        self.p("2", "NB2", bezeichnung='Notebook 14" FHD')
        self.assertEqual([e.herstellernummer for e in katalog.treffer(self.regel)], ["NB2"])
