"""PC-Systeme aus der API-Preisliste: Vorlage „nur Preisliste von“ und Befehl pc_systeme_anlegen (Auftrag des Nutzers 15.12.2026)."""
from decimal import Decimal as D
from io import StringIO
from types import SimpleNamespace

from django.core.exceptions import ValidationError

from django.core.management import call_command
from django.test import TestCase

from . import systeme
from .models import Artikel, Kategorie, Lieferant, Preislistenartikel, Steuersatz, Systemplatz, Systemvorlage
from .pc_systeme_api import CPU, GEHAEUSE, GPU, KUEHLER, MAINBOARD, NETZTEIL, RAM, SSD, SYSTEME

ART = Systemplatz.Art


class NurLieferantTest(TestCase):
    def setUp(self):
        self.st = Steuersatz.objects.get_or_create(nummer=1, defaults={"bezeichnung": "19", "prozent": D("19")})[0]
        self.api = Lieferant.objects.create(nummer="L1", name1="API GmbH", kurzname="API")
        self.kos = Lieferant.objects.create(nummer="L2", name1="Kosatec", kurzname="KOS")
        self.v = Systemvorlage.objects.create(name="Test", preisart="marge", preiswert=D("20"))
        self.platz = Systemplatz.objects.create(vorlage=self.v, art=ART.CPU, lieferanten_kategorien="CPUs", stichwoerter="8600G")
        self.p_api = Preislistenartikel.objects.create(lieferant=self.api, bestellnummer="A1", bezeichnung="AMD Ryzen 5 8600G",
                                                       kategorie="CPUs", ek=D("90"), bestand=50)
        self.p_kos = Preislistenartikel.objects.create(lieferant=self.kos, bestellnummer="K1", bezeichnung="AMD Ryzen 5 8600G Tray",
                                                       kategorie="AMD CPUs", ek=D("80"), bestand=50)

    def test_ohne_lieferant_gewinnt_der_guenstigste(self):
        self.assertEqual(systeme.kandidaten(self.platz, ohne_gpu=False)[0], self.p_kos)

    def test_nur_preisliste_von_api(self):
        self.v.lieferant = self.api
        self.v.save()
        self.platz.refresh_from_db()
        self.assertEqual(systeme.kandidaten(self.platz, ohne_gpu=False), [self.p_api])
        self.assertFalse(systeme.passt(self.platz, self.p_kos, ohne_gpu=False))
        e = systeme.zusammenstellen(self.v)
        self.assertTrue(e["vollstaendig"], e["meldung"])
        self.v.refresh_from_db()
        self.assertEqual(self.v.artikel.komponenten.get(platz=self.platz).preislistenartikel, self.p_api)
        # Marge 20 %: 90 / 0,8 = 112,50
        self.assertEqual(e["vk"], D("112.50"))

    def test_fester_platz_von_anderem_lieferanten_passt_nicht(self):
        self.platz.fest = True
        self.platz.save()
        self.v.lieferant = self.api
        self.v.save()
        self.platz.refresh_from_db()
        self.assertFalse(systeme.passt(self.platz, self.p_kos, ohne_gpu=False))
        self.assertTrue(systeme.passt(self.platz, self.p_api, ohne_gpu=False))


class PcSystemeAnlegenTest(TestCase):
    """Für jeden Baustein liegt ein passender API-Artikel vor; der Befehl legt alle 40 Systeme offline an."""

    def setUp(self):
        self.st = Steuersatz.objects.get_or_create(nummer=1, defaults={"bezeichnung": "19", "prozent": D("19")})[0]
        self.api = Lieferant.objects.create(nummer="70272", name1="API GmbH", kurzname="API")
        self.kos = Lieferant.objects.create(nummer="70016", name1="Kosatec", kurzname="KOS")
        self.win = Artikel.objects.create(nummer="21882", typ="A", bezeichnung="MS Windows 11 Professional ESD", steuersatz=self.st,
                                          ek_manuell=D("10.34"), vk1=D("24"))
        for name in ("AMD Ryzen 5", "AMD Ryzen 7", "Intel Core-i5", "Intel Core-i7"):
            Kategorie.objects.create(name=name)
        n = 0
        for gruppe in (GEHAEUSE, NETZTEIL, KUEHLER, MAINBOARD, CPU, RAM, SSD, GPU):
            for kat, stich, _aus, ek_min, ek_max in gruppe.values():
                n += 1
                Preislistenartikel.objects.create(lieferant=self.api, bestellnummer=f"A{n}", bezeichnung=" ".join(stich) + " retail",
                                                  kategorie=kat or "Solid State Drives", ek=D(ek_min) + D("1"), bestand=50)
                # Kosatec günstiger mit gleichem Namen: darf nicht gewählt werden
                Preislistenartikel.objects.create(lieferant=self.kos, bestellnummer=f"K{n}", bezeichnung=" ".join(stich) + " tray",
                                                  kategorie=kat or "SSD", ek=D(ek_min), bestand=50)

    def befehl(self, *args):
        aus = StringIO()
        call_command("pc_systeme_anlegen", *args, stdout=aus)
        return aus.getvalue()

    def test_probe_speichert_nichts(self):
        text = self.befehl("--probe")
        self.assertIn("Probelauf", text)
        self.assertEqual(Systemvorlage.objects.count(), 0)
        self.assertFalse(Artikel.objects.filter(typ="G").exists())

    def test_legt_40_systeme_offline_aus_api_an(self):
        text = self.befehl()
        self.assertEqual(Systemvorlage.objects.count(), 40)
        self.assertEqual(len(SYSTEME), 40)
        for v in Systemvorlage.objects.select_related("artikel", "lieferant"):
            self.assertTrue(v.vollstaendig, f"{v.name}: {v.meldung}")
            self.assertEqual((v.im_shop, v.artikel.online, v.lieferant, v.preisart, v.preiswert), (False, False, self.api, "marge", D("20")))
            teile = v.artikel.komponenten.select_related("preislistenartikel")
            self.assertTrue(all(k.preislistenartikel.lieferant_id == self.api.pk for k in teile if k.preislistenartikel_id))
            self.assertTrue(teile.filter(komponente=self.win).exists())
        self.assertEqual(Systemvorlage.objects.filter(kategorie__name="AMD Ryzen 5").count(), 10)
        self.assertEqual(Systemvorlage.objects.filter(plaetze__art=ART.GPU).count(), 38)  # zwei Office-PCs mit APU
        nummern = sorted(Artikel.objects.filter(typ="G").values_list("nummer", flat=True))
        zeile = next(z for z in text.splitlines() if z.startswith("Artikelnummern: "))
        self.assertEqual(sorted(zeile.removeprefix("Artikelnummern: ").split(", ")), nummern)  # echte G-Nummern, kein „–“
        # zweiter Lauf: nichts doppelt
        self.befehl()
        self.assertEqual(Systemvorlage.objects.count(), 40)
        self.assertEqual(Artikel.objects.filter(typ="G").count(), 40)

    def test_bezeichnung_aus_den_teilen(self):
        self.befehl()
        bez = {v.name: v.artikel.bezeichnung for v in Systemvorlage.objects.select_related("artikel")}
        self.assertEqual(bez["PC System AMD Ryzen 5 5500 RTX 5060"],
                         "PC System AMD Ryzen 5 5500 / DDR4 16GB / SSD 500GB / RTX 5060 8GB / Win 11 Pro")
        self.assertEqual(bez["PC System AMD Ryzen 5 8500G Office"], "PC System AMD Ryzen 5 8500G / DDR5 16GB / SSD 1TB / Win 11 Pro")
        self.assertEqual(bez["PC System Intel Core i5-12400F RTX 3050 Plus"],
                         "PC System Intel Core i5-12400F B760 / DDR4 16GB / SSD 1TB / RTX 3050 6GB / Win 11 Pro")
        self.assertEqual(bez["PC System Intel Core i7-14700F RX 9070 XT"],
                         "PC System Intel Core i7-14700F / DDR4 32GB / SSD 1TB / RX 9070 XT / Win 11 Pro")
        self.assertEqual(len(set(bez.values())), 40)  # keine zwei gleich lautenden Systeme
        self.assertTrue(all(b.startswith("PC System ") and len(b) <= 100 for b in bez.values()))

    def test_name_folgt_dem_teil(self):
        self.befehl()
        v = Systemvorlage.objects.get(name="PC System AMD Ryzen 5 5500 RTX 5060")
        cpu = v.artikel.komponenten.get(platz__art=ART.CPU).preislistenartikel
        cpu.bezeichnung = "AMD Ryzen 5 5500X3D 4,0GHz AM4 Box"  # erfüllt die Regel (Stichwort 5500) weiter
        cpu.save()
        systeme.zusammenstellen(v)
        v.artikel.refresh_from_db()
        self.assertTrue(v.artikel.bezeichnung.startswith("PC System AMD Ryzen 5 5500X3D / DDR4 16GB"), v.artikel.bezeichnung)

    def test_alte_namen_werden_umbenannt_teile_und_nummern_bleiben(self):
        self.befehl()
        vorher = {}
        for d in SYSTEME:  # Stand wie nach dem ersten Lauf auf dem Server (Version 0.62.10)
            v = Systemvorlage.objects.get(name=d["name"])
            Systemvorlage.objects.filter(pk=v.pk).update(name=d["alter_name"], namensmuster="{name}: {CPU} / {GPU} / {RAM} / {SSD} / {OS}")
            systeme.zusammenstellen(v)
            v.refresh_from_db()
            self.assertTrue(v.artikel.bezeichnung.startswith(d["alter_name"]))
            vorher[v.pk] = (v.artikel.nummer, sorted(v.artikel.komponenten.values_list("preislistenartikel_id", flat=True), key=str))
        text = self.befehl()
        self.assertEqual(text.count("umbenannt"), 40)
        self.assertEqual(Systemvorlage.objects.count(), 40)
        for v in Systemvorlage.objects.select_related("artikel"):
            self.assertTrue(v.artikel.bezeichnung.startswith("PC System ") and " / " in v.artikel.bezeichnung, v.artikel.bezeichnung)
            self.assertFalse(v.artikel.online)
            self.assertEqual(vorher[v.pk], (v.artikel.nummer, sorted(v.artikel.komponenten.values_list("preislistenartikel_id", flat=True),
                                                                      key=str)))
        self.assertNotIn("umbenannt", self.befehl())  # dritter Lauf: nichts mehr zu tun

    def test_zielpreise_liegen_in_den_vorgaben(self):
        spannen = {"R5": (815, 1490), "R7": (1149, 2350), "I5": (1090, 1490), "I7": (1590, 2890)}
        for d in SYSTEME:
            lo, hi = spannen[d["klasse"]]
            self.assertTrue(lo * 0.97 <= d["ziel"] <= hi * 1.01, d["name"])
        self.assertEqual(len({d["name"] for d in SYSTEME}), 40)
        self.assertTrue(all(len(d["name"]) <= 100 for d in SYSTEME))

    def test_maske_zeigt_die_teile_im_reiter_komponenten(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from apps.kern.models import Mandant
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.befehl()
        v = Systemvorlage.objects.get(name="PC System AMD Ryzen 5 5600 RTX 5060")
        self.client.force_login(get_user_model().objects.create_superuser("chef", "c@example.test", "x" * 14))
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()
        r = self.client.get(reverse("stammdaten:artikel_bearbeiten", args=[v.artikel.pk]))
        self.assertEqual(r.status_code, 200)
        text = r.content.decode()
        self.assertIn("hier nur zur Ansicht", text)
        self.assertIn("MS Windows 11 Professional ESD", text)  # Windows steht in derselben Tabelle
        self.assertIn("Gruppenpreis (VK1)", text)
        self.assertNotIn("data-komponentensuche", text)  # kein Editor: die Vorlage pflegt die Teile
        for k in v.artikel.komponenten.filter(preislistenartikel__isnull=False).select_related("preislistenartikel"):
            self.assertIn(k.preislistenartikel.bezeichnung, text)
        self.assertIn("Ryzen 5 5600 retail", text)
        self.assertIn("5060 8GB retail", text)

    def test_preisregel_im_reiter_preise_aendern(self):
        """Preisregel der Vorlage im Reiter Preise, live und beim Speichern (Wunsch des Nutzers 18.12.2026)."""
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from apps.kern.models import Mandant
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.befehl()
        v = Systemvorlage.objects.get(name="PC System AMD Ryzen 5 5600 RTX 5060")
        self.client.force_login(get_user_model().objects.create_superuser("chef", "c@example.test", "x" * 14))
        sitzung = self.client.session
        sitzung["mandant_id"] = m.pk
        sitzung.save()
        url = reverse("stammdaten:artikel_bearbeiten", args=[v.artikel.pk])
        r = self.client.get(url)
        self.assertContains(r, "data-systempreis")
        self.assertContains(r, '<option value="marge" selected>')
        self.assertContains(r, 'value="20,00"')

        def daten(**extra):  # das Formular so absenden, wie es angezeigt wurde
            d = {}
            for formular in (r.context["form"], r.context["tabs"][0]["form"]) + tuple(
                    t["extra"] for t in r.context["tabs"] if t.get("extra") is not None and hasattr(t["extra"], "fields")):
                for f in formular:
                    wert = f.value()
                    if isinstance(wert, bool):
                        if wert:
                            d[f.html_name] = "on"
                    elif isinstance(wert, (list, tuple)):
                        d[f.html_name] = [str(x) for x in wert]
                    elif wert is not None:
                        d[f.html_name] = str(wert)
            d.update(extra)
            return d

        vorher = v.artikel.vk1
        r2 = self.client.post(url, daten(sys_preisart="marge", sys_preiswert="25,00"))
        self.assertEqual(r2.status_code, 200, r2.content.decode()[:2000])
        v.refresh_from_db()
        v.artikel.refresh_from_db()
        self.assertEqual((v.preisart, v.preiswert), ("marge", D("25.00")))
        self.assertGreater(v.artikel.vk1, vorher)  # neu gerechnet
        self.assertEqual(v.artikel.vk1, v.artikel.vk3)
        r3 = self.client.post(url, daten(sys_preisart="marge", sys_preiswert="100"))
        self.assertEqual(r3.status_code, 422)
        self.assertContains(r3, "Marge unter 100", status_code=422)
        self.assertEqual(self.client.post(url, daten(sys_preisart="marge", sys_preiswert="NaN")).status_code, 422)
        # eigener Aufschlag nur für VK2 (Wunsch des Nutzers 23.12.2026): VK1 und VK3 folgen weiter der Regel
        nach_regel = v.artikel.vk1
        r4 = self.client.post(url, daten(sys_preisart="marge", sys_preiswert="25,00", sys_aufschlag_vk1="", sys_aufschlag_vk2="5,5", sys_aufschlag_vk3=""))
        self.assertEqual(r4.status_code, 200, r4.content.decode()[:2000])
        v.refresh_from_db()
        v.artikel.refresh_from_db()
        self.assertEqual((v.aufschlag_vk1, v.aufschlag_vk2, v.aufschlag_vk3), (None, D("5.50"), None))
        self.assertEqual((v.artikel.vk1, v.artikel.vk3), (nach_regel, nach_regel))
        self.assertLess(v.artikel.vk2, nach_regel)
        self.assertContains(self.client.get(url), 'value="5,50"')
        for falsch in ("-1", "abc", "NaN", "10000"):
            r5 = self.client.post(url, daten(sys_preisart="marge", sys_preiswert="25,00", sys_aufschlag_vk2=falsch))
            self.assertContains(r5, "Aufschlag VK2", status_code=422)
        self.client.post(url, daten(sys_preisart="marge", sys_preiswert="25,00", sys_aufschlag_vk2=""))  # geleert: Regel gilt wieder
        v.refresh_from_db()
        v.artikel.refresh_from_db()
        self.assertEqual((v.aufschlag_vk2, v.artikel.vk2), (None, nach_regel))

    def test_preis_marge_auf_teile_windows_mit_eigenem_vk(self):
        """Entscheidung des Nutzers 17.12.2026: 20 % Marge nur auf die Preislistenteile, Windows mit seinem VK1 (24 €);
        die VK je Zeile ergeben zusammen den Gruppenpreis."""
        from .preise import gruppen_kalkulation
        self.befehl()
        v = Systemvorlage.objects.select_related("artikel").get(name="PC System AMD Ryzen 5 5500 RTX 5060")
        teile = v.artikel.komponenten.filter(preislistenartikel__isnull=False).select_related("preislistenartikel")
        ek_teile = sum(k.preislistenartikel.ek * k.menge for k in teile)
        self.assertEqual(v.artikel.vk1, (ek_teile / D("0.8") + D("24")).quantize(D("0.01")))
        k = gruppen_kalkulation(v.artikel)
        self.assertEqual(len(k["zeilen"]), teile.count() + 1)
        self.assertEqual(next(z for z in k["zeilen"] if z["nummer"] == "21882")["vk"], D("24"))
        self.assertTrue(all(z["marge"] == D("20.00") for z in k["zeilen"] if z["typ"] == "P"))
        self.assertLessEqual(abs(k["vk"] - k["preis"]), D("0.05"))  # nur Cent-Rundung je Zeile

    def test_unbekannter_windows_artikel(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            self.befehl("--windows", "99999")


class KurzformTest(TestCase):
    """Kurzformen aus echten API-Bezeichnungen (Stand 16.12.2026)."""

    def k(self, art, text):
        return systeme.kurzform(art, SimpleNamespace(bezeichnung=text))

    def test_cpu(self):
        self.assertEqual(self.k("CPU", "AMD Ryzen 5 5600XT 4,7GHz AM4 35MB Cache"), "AMD Ryzen 5 5600XT")
        self.assertEqual(self.k("CPU", "AMD Ryzen 5 8500G 5,0GHz AM5 22MB Cache Tray"), "AMD Ryzen 5 8500G")
        self.assertEqual(self.k("CPU", "AMD AM4 Ryzen 3 Box 4 Core 3200G 3,6GHz 65W"), "AMD Ryzen 3 3200G")  # Fall 25010, 16.12.2026
        self.assertEqual(self.k("CPU", "AMD Ryzen 7 PRO 5750G 3,8GHz AM4 Tray"), "AMD Ryzen 7 5750G")
        self.assertEqual(self.k("CPU", "Intel Core i5 12400F LGA1700 18MB Cache 2,5GHz retail"), "Intel Core i5-12400F")
        self.assertEqual(self.k("CPU", "Intel Core i7-14700K 3,4GHz"), "Intel Core i7-14700K")
        self.assertEqual(self.k("CPU", "Intel Core Ultra 5 225F LGA1851 20MB Cache 3,3GHz retail"), "Intel Core Ultra 5 225F")
        self.assertEqual(self.k("CPU", "Intel Core Ultra 7 270K Plus LGA1851 retail"), "Intel Core Ultra 7 270K Plus")

    def test_ram_ssd(self):
        self.assertEqual(self.k("RAM", "DDR4 32GB PC 2400 CL14 CORSAIR KIT (2x16GB) Vengeance Black retail"), "DDR4 32GB")
        self.assertEqual(self.k("RAM", "Kingston FURY DDR5 Kit 2x8GB 5600"), "DDR5 16GB")
        self.assertEqual(self.k("SSD", "Intenso M.2 SSD PCIe MI500 500GB Gen.4x4 NVME 1.4 intern retail"), "SSD 500GB")
        self.assertEqual(self.k("SSD", "HP SSD Value 1TB intern M.2 2280 PCIe 4.0x4 (NVMe)"), "SSD 1TB")

    def test_gpu(self):
        self.assertEqual(self.k("GPU", "ASUS DUAL-RTX3050-O6G 6GB GDDR6 HDMI DP"), "RTX 3050 6GB")
        self.assertEqual(self.k("GPU", "ASRock RX9070XT CL 16 16GB DDR6 HDMI/3xDP"), "RX 9070 XT 16GB")
        self.assertEqual(self.k("GPU", "ASRock RX9070GRE CL 12G 12GB DDR6 HDMI/3xDP"), "RX 9070 GRE 12GB")
        self.assertEqual(self.k("GPU", "ASRock RX9070 CL 16G 16GB DDR6 HDMI/3xDP"), "RX 9070 16GB")
        self.assertEqual(self.k("GPU", "Gainward GeForce RTX 5060 Ti Python III 8GB GDDR7"), "RTX 5060 Ti 8GB")

    def test_os_office_und_rueckfall(self):
        self.assertEqual(self.k("OS", "MS Windows 11 Professional ESD"), "Win 11 Pro")
        self.assertEqual(self.k("OS", "Microsoft Windows 11 Home 64bit DE"), "Win 11 Home")
        self.assertEqual(self.k("OFFICE", "MS Office 2024 Home ESD"), "Office")
        self.assertEqual(self.k("GEHAEUSE", "XPG Valor Mesh Midi, schwarz"), "XPG Valor Mesh Midi")
        self.assertEqual(self.k("CPU", "Unbekannter Prozessor, Box"), "Unbekannter Prozessor")

    def test_muster_mit_kurzform_ist_erlaubt(self):
        v = Systemvorlage(name="Test", namensmuster="PC System {CPU_KURZ} / {RAM_KURZ} / {GPU_KURZ} / {OFFICE_KURZ}")
        v.clean()
        v.namensmuster = "{CPU_KLEIN}"
        with self.assertRaises(ValidationError):
            v.clean()


class SystembestandTest(TestCase):
    """Bestand eines PC-Systems = kleinster Bestand der Lieferantenartikel (Wunsch des Nutzers 17.12.2026)."""

    def test_kleinster_lieferantenbestand_windows_zaehlt_nicht(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from apps.kern.models import Mandant
        from apps.lager.models import gruppen_verfuegbar
        from .models import GruppenKomponente
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.get_or_create(nummer=1, defaults={"bezeichnung": "19", "prozent": D("19")})[0]
        api = Lieferant.objects.create(nummer="70272", name1="API GmbH", kurzname="API")
        g = Artikel.objects.create(nummer="25099", typ="G", bezeichnung="PC System Test", steuersatz=st)
        win = Artikel.objects.create(nummer="21882", typ="A", bezeichnung="MS Windows 11 Professional ESD", steuersatz=st, vk1=D("24"))
        for n, (teil, bestand) in enumerate([("Gehäuse", 20), ("Mainboard", 50), ("CPU", 100), ("Arbeitsspeicher", 36), ("Netzteil", 28),
                                             ("Kühler", 15), ("SSD", 65), ("Grafikkarte", 6)], start=1):
            p = Preislistenartikel.objects.create(lieferant=api, bestellnummer=f"T{n}", bezeichnung=teil, ek=D("10"), bestand=bestand)
            GruppenKomponente.objects.create(gruppe=g, preislistenartikel=p, menge=1, reihenfolge=n)
        GruppenKomponente.objects.create(gruppe=g, komponente=win, menge=1, reihenfolge=9)  # Windows ohne Lagerbestand
        self.assertEqual(gruppen_verfuegbar(m, g), 6)
        self.client.force_login(get_user_model().objects.create_superuser("chef", "c@example.test", "x" * 14))
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()
        r = self.client.get(reverse("lager:artikel", args=[g.pk]))
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.context["bestand"], 6)
        self.assertContains(r, "kleinster Bestand der Lieferantenartikel")
