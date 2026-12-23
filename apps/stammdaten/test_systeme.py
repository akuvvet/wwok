"""Komplettsysteme aus Preislistenartikeln (Systemvorlagen, Version 0.62.0)."""
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant

from . import systeme
from .models import (Artikel, GruppenKomponente, Kategorie, Kunde, Lieferant, PreisVorgabe, Preislistenartikel, Steuersatz,
                     Systemplatz, Systemvorlage, Systemwechsel)
from .preise import gruppen_kalkulation

ART = Systemplatz.Art


class SystemBasis(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.st = Steuersatz.objects.get_or_create(nummer=1, defaults={"bezeichnung": "19", "prozent": D("19")})[0]
        self.api = Lieferant.objects.create(nummer="L1", name1="API GmbH", kurzname="API")
        self.kos = Lieferant.objects.create(nummer="L2", name1="Kosatec", kurzname="KOS")
        self.kat = Kategorie.objects.create(name="PC-Systeme")
        self.montage = Artikel.objects.create(nummer="M1", typ="L", bezeichnung="Montage", steuersatz=self.st, vk1=D("50"), kosten=D("20"))
        self.v = Systemvorlage.objects.create(name="Einsteiger AMD", kategorie=self.kat, preisart="aufschlag", preiswert=D("10"),
                                              montage=self.montage, im_shop=True, namensmuster="{name}: {CPU} / {RAM} / {GPU}")
        self.gehaeuse = self.platz(ART.GEHAEUSE, "Gehäuse", fest=True)
        self.cpu = self.platz(ART.CPU, "Prozessor", stichwoerter="AM5")
        self.ram = self.platz(ART.RAM, "Speicher", stichwoerter="DDR5", menge=2)
        self.n = 0

    def platz(self, art, kategorie, **kw):
        return Systemplatz.objects.create(vorlage=self.v, art=art, lieferanten_kategorien=kategorie, reihenfolge=list(ART.values).index(art), **kw)

    def p(self, bezeichnung, kategorie, ek, bestand=10, lieferant=None):
        self.n = getattr(self, "n", 0) + 1
        return Preislistenartikel.objects.create(lieferant=lieferant or self.api, bestellnummer=f"B{self.n}", herstellernummer=f"H{self.n}",
                                                 bezeichnung=bezeichnung, kategorie=kategorie, ek=D(ek), bestand=bestand)

    def grundausstattung(self):
        self.g1 = self.p("Gehäuse Midi Schwarz, ATX", "PC > Gehäuse", "40")
        self.c1 = self.p("AMD Ryzen 5 8600G AM5, Box", "PC > Prozessor", "150")
        self.r1 = self.p("Kingston 16GB DDR5-5600, CL40", "PC > Speicher", "45")

    def zusammen(self, **kw):
        e = systeme.zusammenstellen(self.v, **kw)
        self.v.refresh_from_db()
        return e

    def teile(self):
        return {k.platz.art: k.preislistenartikel for k in self.v.artikel.komponenten.filter(platz__isnull=False)}


class EigenerAufschlagTest(SystemBasis):
    """Eigener Aufschlag je Preisstufe; ohne Eintrag gilt die Preisregel (Wunsch des Nutzers 23.12.2026)."""

    def test_je_stufe_sonst_regel(self):
        self.grundausstattung()  # Teile-EK 40 + 150 + 2 × 45 = 280, Regel 10 %, Montage 50
        self.v.aufschlag_vk2, self.v.aufschlag_vk3 = D("5"), D("0")
        self.v.save()
        e = self.zusammen()
        a = self.v.artikel
        self.assertEqual((a.vk1, a.vk2, a.vk3), (D("358"), D("344"), D("330")))
        self.assertIn("358.00 / 344.00 / 330.00", e["meldung"])
        self.v.aufschlag_vk1 = D("20")
        self.v.save()
        self.zusammen()
        a.refresh_from_db()
        self.assertEqual((a.vk1, a.vk2), (D("386"), D("344")))
        from .preise import gruppen_kalkulation
        self.assertEqual(gruppen_kalkulation(a)["vk"], D("386"))  # Summe der Teile bleibt der Systempreis


class ZusammenstellenTest(SystemBasis):
    def test_erstes_zusammenstellen_legt_g_artikel_aus_p_komponenten_an(self):
        self.grundausstattung()
        self.p("AMD Ryzen 5 9600X AM5, Box", "PC > Prozessor", "190")  # teurer
        e = self.zusammen()
        self.assertTrue(e["vollstaendig"], e["meldung"])
        a = self.v.artikel
        self.assertEqual((a.typ, a.kategorie, a.online), ("G", self.kat, True))
        self.assertEqual(self.teile(), {ART.GEHAEUSE: self.g1, ART.CPU: self.c1, ART.RAM: self.r1})
        self.assertEqual(a.komponenten.get(platz=self.ram).menge, D("2"))
        self.assertTrue(a.komponenten.filter(komponente=self.montage).exists())  # Montage als Leistung dabei
        self.assertEqual(a.bezeichnung, "Einsteiger AMD: AMD Ryzen 5 8600G AM5 / Kingston 16GB DDR5-5600")  # {GPU} leer → entfällt
        # EK 40 + 150 + 2 × 45 = 280; + 10 % = 308; + Montage-VK 50 = 358
        self.assertEqual((e["ek"], a.vk1, a.vk2, a.vk3), (D("280"), D("358.00"), D("358.00"), D("358.00")))
        self.assertFalse(Artikel.objects.filter(typ="A").exists())  # kein A-Artikel (Fachregel Typ P bleibt)

    def test_ohne_kriterien_kein_artikel(self):
        Systemplatz.objects.create(vorlage=self.v, art=ART.SSD)  # weder Kategorie noch Stichwort
        e = self.zusammen()
        self.assertFalse(e["vollstaendig"])
        self.assertIn("Kriterien fehlen", e["meldung"])
        self.assertIsNone(self.v.artikel)

    def test_ausgefallene_komponente_wird_ersetzt_und_protokolliert(self):
        self.grundausstattung()
        self.zusammen()
        r2 = self.p("Corsair 16GB DDR5-6000, CL36", "PC > Speicher", "52")
        self.zusammen()
        self.assertEqual(self.teile()[ART.RAM], self.r1)  # passt noch: bleibt, auch wenn es Alternativen gibt
        self.r1.bestand = 2
        self.r1.save()
        e = self.zusammen()
        self.assertTrue(e["vollstaendig"])
        self.assertEqual(self.teile()[ART.RAM], r2)
        w = Systemwechsel.objects.filter(vorlage=self.v, platz="Arbeitsspeicher").first()
        self.assertIn("Kingston", w.alt)
        self.assertIn("Corsair", w.neu)
        self.assertIn("nicht mehr lieferbar", w.grund)
        self.assertEqual(self.v.artikel.vk1, D("373.40"))  # 40 + 150 + 2 × 52 = 294 → 323,40 + 50

    def test_neu_zusammenstellen_nimmt_guenstigste_feste_bleiben(self):
        self.grundausstattung()
        self.zusammen()
        g2 = self.p("Gehäuse Mini, billig", "PC > Gehäuse", "20")
        c2 = self.p("AMD Ryzen 5 8500G AM5", "PC > Prozessor", "120")
        self.zusammen(neu_waehlen=True)
        self.assertEqual(self.teile()[ART.CPU], c2)
        self.assertEqual(self.teile()[ART.GEHAEUSE], self.g1)  # fest
        self.assertNotEqual(g2, self.g1)

    def test_festes_gehaeuse_faellt_aus_system_offline(self):
        self.grundausstattung()
        self.zusammen()
        self.p("Anderes Gehäuse", "PC > Gehäuse", "30")
        self.g1.bestand = 0
        self.g1.save()
        e = self.zusammen()
        self.assertFalse(e["vollstaendig"])
        self.assertIn("Gehäuse (fest)", e["meldung"])
        self.assertEqual(self.teile()[ART.GEHAEUSE], self.g1)  # wird nie getauscht
        self.assertFalse(self.v.artikel.online)

    def test_kein_ersatz_offline_teile_bleiben(self):
        self.grundausstattung()
        self.zusammen()
        self.r1.bestand = 0
        self.r1.save()
        e = self.zusammen()
        self.assertFalse(e["vollstaendig"])
        self.assertIn("Arbeitsspeicher: kein passender Artikel", e["meldung"])
        self.assertFalse(self.v.artikel.online)
        self.assertEqual(self.teile()[ART.RAM], self.r1)
        self.r1.bestand = 20
        self.r1.save()
        self.assertTrue(self.zusammen()["vollstaendig"])
        self.v.artikel.refresh_from_db()
        self.assertTrue(self.v.artikel.online)

    def test_ohne_grafikkarte_keine_f_cpu(self):
        self.g1 = self.p("Gehäuse", "PC > Gehäuse", "40")
        self.p("Kingston 16GB DDR5", "PC > Speicher", "45")
        f_cpu = self.p("AMD Ryzen 5 7500F AM5, Tray", "PC > Prozessor", "110")
        g_cpu = self.p("AMD Ryzen 5 8600G AM5, Box", "PC > Prozessor", "150")
        self.zusammen()
        self.assertEqual(self.teile()[ART.CPU], g_cpu)
        self.platz(ART.GPU, "Grafikkarte")
        gpu = self.p("RTX 4060 8GB", "PC > Grafikkarte", "280")
        self.zusammen(neu_waehlen=True)
        self.assertEqual(self.teile()[ART.CPU], f_cpu)  # mit Grafikkarte ist die F-CPU erlaubt
        self.assertEqual(self.teile()[ART.GPU], gpu)
        self.assertIn("RTX 4060 8GB", self.v.artikel.bezeichnung)

    def test_f_cpu_erkennung(self):
        for name in ("Intel Core i5-14400F", "Core i7-14700KF Box", "Ryzen 5 8400F"):
            self.assertTrue(systeme.OHNE_GRAFIK.search(name), name)
        for name in ("AMD Ryzen 5 5600X", "Ryzen 7 5800X3D", "Ryzen 5 5600"):
            self.assertTrue(systeme.OHNE_GRAFIK.search(name), name)
        for name in ("Ryzen 5 8600G", "Intel Core i5-14400", "Ryzen 7 9700X", "Ryzen 7 7800X3D", "Ryzen 5 5600G", "Ryzen 5 5600GT"):
            self.assertFalse(systeme.OHNE_GRAFIK.search(name), name)

    def test_moeglichst_ein_lieferant(self):
        self.p("Gehäuse A", "PC > Gehäuse", "40")
        self.p("Ryzen AM5 G", "PC > Prozessor", "150")
        r_api = self.p("DDR5 16GB A", "PC > Speicher", "45")
        r_kos = self.p("DDR5 16GB K", "PC > Speicher", "44", lieferant=self.kos)  # 1 € günstiger, aber anderer Lieferant
        self.zusammen()
        self.assertEqual(self.teile()[ART.RAM], r_api)
        self.v.ein_lieferant = False
        self.v.save()
        self.zusammen(neu_waehlen=True)
        self.assertEqual(self.teile()[ART.RAM], r_kos)

    def test_ek_budget(self):
        self.grundausstattung()
        self.v.ek_budget = D("250")
        self.v.save()
        e = self.zusammen()
        self.assertFalse(e["vollstaendig"])
        self.assertIn("über Budget", e["meldung"])
        self.assertFalse(self.v.artikel.online)

    def test_preisarten_und_rundung(self):
        self.v.montage = None
        self.v.preisart, self.v.preiswert = "marge", D("20")
        self.assertEqual(systeme.preis(self.v, D("280")), D("350.00"))
        self.v.preisart, self.v.preiswert = "pauschal", D("75")
        self.assertEqual(systeme.preis(self.v, D("280")), D("355.00"))
        PreisVorgabe.objects.create(rundung_99=True)
        self.assertEqual(systeme.preis(self.v, D("280")), D("355.99"))
        self.assertIsNone(systeme.preis(self.v, D("0")))

    def test_vorlage_aus_nimmt_offline(self):
        self.grundausstattung()
        self.zusammen()
        self.v.aktiv = False
        self.v.save()
        self.zusammen()
        self.assertFalse(self.v.artikel.online)


class SystemartikelVerwendungTest(SystemBasis):
    def setUp(self):
        super().setUp()
        self.grundausstattung()
        self.zusammen()
        self.a = self.v.artikel

    def test_ek_und_kalkulation_aus_preisliste(self):
        self.assertEqual(Artikel.objects.get(pk=self.a.pk).ek_errechnet, D("300"))  # 280 + Montage-Kosten 20
        k = gruppen_kalkulation(self.a)
        p_zeilen = [z for z in k["zeilen"] if z["typ"] == "P"]
        self.assertEqual(len(p_zeilen), 3)
        self.assertEqual({z["lieferant"] for z in p_zeilen}, {"API"})

    def test_beleg_legt_p_unterpositionen_an(self):
        from apps.verkauf.models import Beleg, Belegart
        kunde = Kunde.objects.create(nummer="1", name1="K", preisstufe=1)
        user = get_user_model().objects.create_user("t", password="x" * 14)
        self.client.force_login(user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        b = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=kunde)
        self.client.post(reverse("verkauf:position_neu", args=[b.pk]), {"artikel": self.a.nummer, "menge": "2"})
        kopf = b.positionen.get(artikel=self.a)
        unter = kopf.unterpositionen.all() if hasattr(kopf, "unterpositionen") else b.positionen.filter(gruppe=kopf)
        p = [u for u in unter if u.typ == "P"]
        self.assertEqual(len(p), 3)
        self.assertEqual(next(u for u in p if u.preisliste_artikel == self.r1).menge, D("4"))  # 2 Systeme × 2 Riegel
        self.assertTrue(any(u.artikel == self.montage for u in unter))

    def test_shop_bestand_und_bestandteile(self):
        from apps.shop import services
        from apps.shop.models import Shop
        shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        self.r1.bestand = 9  # 2 je System → 4 Systeme
        self.r1.save()
        self.assertEqual(services.meldebestand(shop, self.a), 4)
        html = services.bestandteile(self.a)
        self.assertIn("2 × Kingston 16GB DDR5-5600, CL40", html)
        self.assertIn("Montage", html)

    def test_preisliste_entfernt_komponente_ersatz_beim_naechsten_lauf(self):
        from apps.einkauf import preislisten
        r2 = self.p("Corsair 16GB DDR5", "PC > Speicher", "52")
        preislisten.entfernen(self.api, [self.r1.bestellnummer], [self.r1.pk])
        self.r1.refresh_from_db()  # bleibt stehen, solange ein System ihn nutzt – mit Bestand 0
        self.assertEqual(self.r1.bestand, 0)
        self.zusammen()
        self.assertEqual(self.teile()[ART.RAM], r2)
        preislisten.entfernen(self.api, [self.r1.bestellnummer], [self.r1.pk])  # jetzt ungenutzt: fällt weg
        self.assertFalse(Preislistenartikel.objects.filter(pk=self.r1.pk).exists())

    def test_festes_gehaeuse_aus_preisliste_entfernt_wird_nicht_getauscht(self):
        from apps.einkauf import preislisten
        self.p("Anderes Gehäuse", "PC > Gehäuse", "30")
        preislisten.entfernen(self.api, [self.g1.bestellnummer], [self.g1.pk])
        e = self.zusammen()
        self.assertFalse(e["vollstaendig"])
        self.assertEqual(self.teile()[ART.GEHAEUSE], self.g1)

    def test_eingegangene_komponente_kommt_als_a_artikel_in_den_beleg(self):
        from apps.verkauf.gruppen import unterpositionen_anlegen
        from apps.verkauf.models import Beleg, Belegart, Position
        eigen = Artikel.objects.create(nummer="A77", bezeichnung="Kingston 16GB DDR5 (eigen)", steuersatz=self.st, vk1=D("60"))
        self.r1.artikel = eigen
        self.r1.save()
        kunde = Kunde.objects.create(nummer="2", name1="K2", preisstufe=1)
        b = Beleg.objects.create(mandant=self.m, art=Belegart.AUFTRAG, kunde=kunde)
        kopf = Position.objects.create(beleg=b, typ="G", artikel=self.a, bezeichnung="PC", menge=D("1"), einzelpreis=D("0"), steuer_prozent=D("19"))
        unterpositionen_anlegen(kopf, self.a, kunde)
        ram = b.positionen.get(gruppe=kopf, artikel=eigen)
        self.assertEqual((ram.typ, ram.menge, ram.einzelpreis), ("A", D("2"), D("60")))
        self.assertFalse(b.positionen.filter(gruppe=kopf, preisliste_artikel=self.r1).exists())

    def test_fehler_im_lauf_nimmt_offline(self):
        from unittest import mock
        self.assertTrue(self.a.online)
        with mock.patch.object(systeme, "zusammenstellen", side_effect=RuntimeError("kaputt")):
            systeme.alle_zusammenstellen([self.v])
        self.a.refresh_from_db()
        self.v.refresh_from_db()
        self.assertFalse(self.a.online)
        self.assertIn("kaputt", self.v.meldung)

    def test_von_hand_ergaenzte_komponente_wird_protokolliert(self):
        extra = Artikel.objects.create(nummer="X1", bezeichnung="Maus", steuersatz=self.st)
        GruppenKomponente.objects.create(gruppe=self.a, komponente=extra)
        self.zusammen()
        self.assertFalse(self.a.komponenten.filter(komponente=extra).exists())
        self.assertTrue(Systemwechsel.objects.filter(vorlage=self.v, grund__contains="nicht in der Vorlage").exists())

    def test_fremder_gruppenartikel_mit_komponenten_nicht_waehlbar(self):
        from django.core.exceptions import ValidationError
        fremd = Artikel.objects.create(nummer="G5", typ="G", bezeichnung="Alt-PC", steuersatz=self.st)
        GruppenKomponente.objects.create(gruppe=fremd, komponente=self.montage)
        v2 = Systemvorlage(name="Zweite", artikel=fremd)
        with self.assertRaises(ValidationError):
            v2.clean()

    def test_maske_laesst_p_komponenten_stehen(self):
        from .masken import komponenten_speichern
        komponenten_speichern(self.a, [(self.montage, D("1"))])
        self.assertEqual(self.a.komponenten.filter(preislistenartikel__isnull=False).count(), 3)

    def test_artikelseite_zeigt_p_komponenten(self):
        user = get_user_model().objects.create_user("t2", password="x" * 14, is_staff=True)
        self.client.force_login(user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        r = self.client.get(reverse("lager:artikel", args=[self.a.pk]))
        self.assertContains(r, "P · API")
        self.assertContains(r, "Arbeitsspeicher:")


@override_settings(SECURE_SSL_REDIRECT=False)
class SystemVerwaltungTest(SystemBasis):
    def setUp(self):
        super().setUp()
        self.client.force_login(get_user_model().objects.create_superuser("chef", "c@example.test", "x" * 14))

    def test_neue_vorlage_bekommt_standardplaetze(self):
        r = self.client.post(reverse("admin:stammdaten_systemvorlage_add"), {
            "name": "Gaming Intel", "aktiv": "on", "namensmuster": "{name}", "preisart": "aufschlag", "preiswert": "15", "ein_lieferant": "on",
            "plaetze-TOTAL_FORMS": "0", "plaetze-INITIAL_FORMS": "0", "wechsel-TOTAL_FORMS": "0", "wechsel-INITIAL_FORMS": "0"})
        self.assertEqual(r.status_code, 302, r.content.decode()[:2000])
        v = Systemvorlage.objects.get(name="Gaming Intel")
        self.assertEqual(v.plaetze.count(), 9)
        self.assertFalse(v.plaetze.get(art=ART.GPU).aktiv)
        self.assertTrue(v.plaetze.get(art=ART.GEHAEUSE).fest)
        self.assertIn("Kriterien fehlen", v.meldung)
        self.assertIsNone(v.artikel)

    def test_aenderungsseite_mit_knopf_und_protokoll(self):
        self.grundausstattung()
        self.zusammen()
        r = self.client.get(reverse("admin:stammdaten_systemvorlage_change", args=[self.v.pk]))
        self.assertContains(r, 'name="_neu_zusammenstellen"')
        self.assertContains(r, "vollständig")
        self.assertContains(r, "Wechsel (Protokoll)")

    def _formular(self, extra=None, loeschen=None):
        daten = {"name": self.v.name, "aktiv": "on", "im_shop": "on", "namensmuster": self.v.namensmuster, "preisart": "aufschlag",
                 "preiswert": "10", "montage": self.montage.pk, "ein_lieferant": "on",
                 "wechsel-TOTAL_FORMS": "0", "wechsel-INITIAL_FORMS": "0"}
        plaetze = list(self.v.plaetze.all())
        for i, pl in enumerate(plaetze):
            daten.update({f"plaetze-{i}-id": pl.pk, f"plaetze-{i}-vorlage": self.v.pk, f"plaetze-{i}-art": pl.art, f"plaetze-{i}-aktiv": "on",
                          f"plaetze-{i}-menge": pl.menge, f"plaetze-{i}-reihenfolge": pl.reihenfolge,
                          f"plaetze-{i}-lieferanten_kategorien": pl.lieferanten_kategorien, f"plaetze-{i}-stichwoerter": pl.stichwoerter,
                          f"plaetze-{i}-mindestbestand": pl.mindestbestand, **({f"plaetze-{i}-fest": "on"} if pl.fest else {}),
                          **({f"plaetze-{i}-DELETE": "on"} if pl == loeschen else {})})
        n = len(plaetze)
        if extra:
            daten.update({f"plaetze-{n}-{k}": v for k, v in extra.items()})
            n += 1
        daten.update({"plaetze-TOTAL_FORMS": str(n), "plaetze-INITIAL_FORMS": str(len(plaetze)), "_continue": "1"})
        return self.client.post(reverse("admin:stammdaten_systemvorlage_change", args=[self.v.pk]), daten)

    def test_platz_loeschen(self):
        self.grundausstattung()
        self.zusammen()
        r = self._formular(loeschen=self.ram)
        self.assertEqual(r.status_code, 302, r.content.decode()[:3000])
        self.assertFalse(Systemplatz.objects.filter(pk=self.ram.pk).exists())
        self.v.refresh_from_db()
        self.assertNotIn(self.r1, [k.preislistenartikel for k in self.v.artikel.komponenten.all()])  # Komponente mit entfernt

    def test_doppelter_platz_verstaendliche_meldung(self):
        r = self._formular(extra={"art": ART.CPU, "aktiv": "on", "menge": "1", "reihenfolge": "0", "mindestbestand": "5", "vorlage": self.v.pk})
        self.assertEqual(r.status_code, 200)
        self.assertContains(r, "Jeden Platz gibt es je Vorlage nur einmal")

    def test_loeschen_deutlich(self):
        r = self.client.get(reverse("admin:stammdaten_systemvorlage_change", args=[self.v.pk]))
        self.assertContains(r, "wird beim Sichern gelöscht")
        self.assertContains(r, "Alle zuklappen")

    def test_gruppenkomponente_braucht_genau_eins(self):
        from django.db import IntegrityError, transaction
        self.grundausstattung()
        g = Artikel.objects.create(nummer="G9", typ="G", bezeichnung="x", steuersatz=self.st)
        with transaction.atomic(), self.assertRaises(IntegrityError):
            GruppenKomponente.objects.create(gruppe=g)


class EigenerArtikelTest(SystemBasis):
    """Software (Windows, Office) als eigener Lagerartikel Typ A (Wunsch des Nutzers 12.12.2026)."""

    def setUp(self):
        super().setUp()
        self.grundausstattung()
        self.win = Artikel.objects.create(nummer="A100", typ="A", bezeichnung="Windows 11 Home, ESD", steuersatz=self.st, ek_manuell=D("80"), vk1=D("120"))
        self.office = Artikel.objects.create(nummer="A101", typ="A", bezeichnung="Office 2024 Home, ESD", steuersatz=self.st,
                                             ek_manuell=D("60"), vk1=D("90"))
        self.os = Systemplatz.objects.create(vorlage=self.v, art=ART.OS, artikel=self.win, reihenfolge=20)  # ohne Kriterien
        self.v.namensmuster = "{name}: {CPU} / {OS} / {OFFICE}"
        self.v.save()

    def test_a_artikel_als_komponente_ohne_kriterien(self):
        Systemplatz.objects.create(vorlage=self.v, art=ART.OFFICE, artikel=self.office, reihenfolge=21)
        e = self.zusammen()
        self.assertTrue(e["vollstaendig"], e["meldung"])
        a = self.v.artikel
        k = a.komponenten.get(platz=self.os)
        self.assertEqual((k.komponente, k.preislistenartikel), (self.win, None))
        self.assertTrue(a.komponenten.filter(komponente=self.office, platz__art=ART.OFFICE).exists())
        self.assertEqual(e["ek"], D("420"))  # 280 + 80 + 60
        self.assertEqual(e["vk"], D("568.00"))  # Aufschlag 10 % nur auf die Teile (280 → 308) + eigener VK 120 + 90 + Montage 50 (Nutzer 17.12.2026)
        self.assertEqual(a.bezeichnung, "Einsteiger AMD: AMD Ryzen 5 8600G AM5 / Windows 11 Home / Office 2024 Home")
        self.assertTrue(Systemwechsel.objects.filter(vorlage=self.v, platz="Betriebssystem", neu__startswith="A100").exists())
        # zweiter Lauf: nichts ändert sich
        self.assertEqual(self.zusammen()["wechsel"], 0)

    def test_wechsel_von_preisliste_auf_eigenen_artikel(self):
        self.os.artikel = None
        self.os.lieferanten_kategorien = "Software"
        self.os.save()
        os_p = self.p("Windows 11 Pro OEM", "Software", "120")
        self.zusammen()
        self.assertTrue(self.v.artikel.komponenten.filter(preislistenartikel=os_p).exists())
        self.os.artikel = self.win
        self.os.save()
        self.zusammen()
        self.assertFalse(self.v.artikel.komponenten.filter(preislistenartikel=os_p).exists())
        self.assertTrue(self.v.artikel.komponenten.filter(komponente=self.win, platz=self.os).exists())
        w = Systemwechsel.objects.filter(vorlage=self.v, platz="Betriebssystem").latest("pk")
        self.assertIn("Windows 11 Pro OEM", w.alt)

    def test_ohne_vk_offline(self):
        self.win.vk1 = None
        self.win.save()
        e = self.zusammen()
        self.assertFalse(e["vollstaendig"])
        self.assertIn("A100 ohne VK", e["meldung"])

    def test_ohne_ek_oder_inaktiv_offline(self):
        self.win.ek_manuell = None
        self.win.save()
        e = self.zusammen()
        self.assertFalse(e["vollstaendig"])
        self.assertIn("A100 ohne EK", e["meldung"])
        self.assertFalse(self.v.artikel.online)
        self.win.ek_manuell, self.win.nicht_aktiv = D("80"), True
        self.win.save()
        self.assertIn("inaktiv", self.zusammen()["meldung"])

    def test_shopbestand_aus_den_lieferantenartikeln(self):
        """Seit 17.12.2026 (Wunsch des Nutzers): Bestand des Systems = kleinster Bestand der Lieferantenartikel;
        eigene Artikel wie Windows begrenzen ihn nicht mehr (vorher: kein Windows am Lager → 0)."""
        from apps.shop import services
        from apps.shop.models import Shop
        self.zusammen()
        shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        erwartet = max(min(int(k.preislistenartikel.bestand // k.menge)
                           for k in self.v.artikel.komponenten.filter(preislistenartikel__isnull=False)) - shop.bestand_puffer, 0)
        self.assertEqual(services.meldebestand(shop, self.v.artikel), erwartet)
        self.assertGreater(erwartet, 0)

    def test_nur_typ_a_erlaubt(self):
        from django.core.exceptions import ValidationError
        self.os.artikel = self.montage  # Leistung
        with self.assertRaises(ValidationError):
            self.os.full_clean()


class NamensmusterTest(SystemBasis):
    def test_unbekannte_platzhalter_abgelehnt(self):
        from django.core.exceptions import ValidationError
        self.v.namensmuster = "{PC-System AMD Ryzen 3 Home}: {Ryzen 3} / {Win 11}"
        with self.assertRaises(ValidationError) as f:
            self.v.full_clean()
        text = str(f.exception.message_dict["namensmuster"])
        self.assertIn("{Ryzen 3}", text)
        self.assertIn("{CPU}", text)

    def test_bekannte_platzhalter_und_fester_text_erlaubt(self):
        self.v.namensmuster = "Home & Surf PC: {name} {CPU} / {RAM} / {SSD} / {OS} / {OFFICE}"
        self.v.full_clean()

    def test_name_ohne_platzhalter(self):
        from django.core.exceptions import ValidationError
        self.v.name = "PC-System Home and Surf {CPU} / {OS}"
        with self.assertRaises(ValidationError) as f:
            self.v.full_clean()
        self.assertIn("name", f.exception.message_dict)
