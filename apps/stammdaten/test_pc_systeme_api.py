"""PC-Systeme aus der API-Preisliste: Vorlage „nur Preisliste von“ und Befehl pc_systeme_anlegen (Auftrag des Nutzers 15.12.2026)."""
from decimal import Decimal as D
from io import StringIO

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
                                          ek_manuell=D("24"))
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

    def test_bezeichnung_ist_der_kurze_name(self):
        self.befehl()
        for v in Systemvorlage.objects.select_related("artikel"):
            self.assertTrue(v.name.startswith("PC System "), v.name)
            self.assertEqual(v.artikel.bezeichnung, v.name)
        self.assertTrue(Systemvorlage.objects.filter(name="PC System AMD Ryzen 5 5600 RTX 5060").exists())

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
            self.assertEqual(v.artikel.bezeichnung, v.name)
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
        for k in v.artikel.komponenten.filter(preislistenartikel__isnull=False).select_related("preislistenartikel"):
            self.assertIn(k.preislistenartikel.bezeichnung, text)
        self.assertIn("Ryzen 5 5600 retail", text)
        self.assertIn("5060 8GB retail", text)

    def test_unbekannter_windows_artikel(self):
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            self.befehl("--windows", "99999")
