"""Wünsche des Nutzers 01.12.2026: In der Artikelmaske rechnen VK und Aufschlag live mit – auch über die Häkchen
„VK1 für alle VKs übernehmen“ / „Aufschlag VK1 % für alle übernehmen“ –, und beim G-Artikel folgt der VK bei „Aufschlag fix“
der Summe der Komponenten, sobald sich eine Komponente oder ihr Preis ändert."""
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.kern.models import Mandant

from .models import Artikel, Artikeltyp, GruppenKomponente, Steuersatz
from .preise import stufenpreis


class PreisLiveTest(TestCase):
    def setUp(self):
        self.st = Steuersatz.objects.get(nummer=1)
        self.ram = Artikel.objects.create(nummer="RAM-1", bezeichnung="RAM 16GB", steuersatz=self.st, ek_manuell=D("40"))
        self.cpu = Artikel.objects.create(nummer="CPU-1", bezeichnung="i7", steuersatz=self.st, ek_manuell=D("300"))
        self.pc = Artikel.objects.create(nummer="PC-1", bezeichnung="PC", typ=Artikeltyp.G, steuersatz=self.st,
                                         aufschlag_vk1=D("35"), aufschlag_vk2=D("35"), aufschlag_vk3=D("35"))
        GruppenKomponente.objects.create(gruppe=self.pc, komponente=self.ram, menge=D("2"))
        GruppenKomponente.objects.create(gruppe=self.pc, komponente=self.cpu, menge=D("1"))

    def test_gruppe_mit_aufschlag_fix_folgt_dem_komponentenpreis(self):
        self.assertEqual(stufenpreis(self.pc, 1), D("513.00"))  # (2 × 40 + 300) × 1,35
        self.cpu.ek_manuell = D("400")
        self.cpu.save()
        self.assertEqual(stufenpreis(Artikel.objects.get(pk=self.pc.pk), 1), D("648.00"))  # (80 + 400) × 1,35

    def test_gruppe_mit_festem_vk_bleibt(self):
        self.pc.vk1 = D("599")
        self.pc.save()
        self.cpu.ek_manuell = D("400")
        self.cpu.save()
        self.assertEqual(stufenpreis(Artikel.objects.get(pk=self.pc.pk), 1), D("599"))

    def test_maske_hat_live_kopplung(self):
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()
        seite = self.client.get(reverse("verkauf:start")).content.decode()
        self.assertIn("function vkVerteilen()", seite)  # „VK1 für alle“ überträgt sofort
        self.assertIn("wurzel.wwokEkNeu = function", seite)  # Komponenten → neuer EK → VK bei Aufschlag fix
        self.assertIn("dlg.wwokEkNeu(", seite)
        maske = self.client.get(reverse("stammdaten:artikel_bearbeiten", args=[self.pc.pk])).content.decode()
        self.assertIn('data-ek="380', maske)  # EK der Gruppe = Summe der Komponenten als Grundlage


class Rundung99Test(TestCase):
    """Wunsch des Nutzers 02.12.2026: „VK auf ,99 aufrunden“ gilt überall, wo der VK aus EK + Aufschlag entsteht."""

    def setUp(self):
        from .models import PreisVorgabe
        PreisVorgabe.objects.all().delete()
        self.vorgabe = PreisVorgabe.objects.create(aufschlag_vk1=D("20"), aufschlag_vk2=D("18"), aufschlag_vk3=D("15"), rundung_99=True)
        self.a = Artikel.objects.create(nummer="T1", bezeichnung="Tinte", steuersatz=Steuersatz.objects.get(nummer=1), ek_manuell=D("18.89"))

    def test_aufschlag_vk_auf_99(self):
        self.assertEqual([stufenpreis(self.a, s) for s in (1, 2, 3)], [D("22.99"), D("22.99"), D("21.99")])  # 22,67 / 22,29 / 21,72

    def test_glatter_betrag_und_fester_vk(self):
        self.a.ek_manuell = D("24.15")  # × 1,2 = 28,98 → 28,99
        self.a.vk3 = D("25.00")  # fest: nie gerundet
        self.assertEqual((stufenpreis(self.a, 1), stufenpreis(self.a, 3)), (D("28.99"), D("25.00")))
        self.a.ek_manuell = D("24.9916")  # × 1,2 = 29,98992 → 29,99 (nicht 30,99)
        self.assertEqual(stufenpreis(self.a, 1), D("29.99"))

    def test_ohne_rundung_kaufmaennisch(self):
        self.vorgabe.rundung_99 = False
        self.vorgabe.save()
        self.assertEqual(stufenpreis(self.a, 1), D("22.67"))

    def test_maske_rundet_live_mit(self):
        from .forms import ArtikelForm
        self.assertIn('data-rund99="1"', str(ArtikelForm(instance=self.a)["vk1"]))


class MindestRohertragTest(TestCase):
    """Wunsch des Nutzers 02.12.2026: Aufschlags-VK mindestens EK + 3 € netto (Globale Aufschläge), dann ,99."""

    def setUp(self):
        from .models import PreisVorgabe
        PreisVorgabe.objects.all().delete()
        self.vorgabe = PreisVorgabe.objects.create(aufschlag_vk1=D("20"), aufschlag_vk2=D("18"), aufschlag_vk3=D("15"), rundung_99=True)
        self.kabel = Artikel.objects.create(nummer="K1", bezeichnung="USB-Kabel", steuersatz=Steuersatz.objects.get(nummer=1), ek_manuell=D("1.04"))

    def test_standard_drei_euro_mit_99(self):
        self.assertEqual(self.vorgabe.mindest_rohertrag, D("3"))
        self.assertEqual(stufenpreis(self.kabel, 1), D("4.99"))  # 1,04 + 3 = 4,04 → 4,99 (statt 1,25)

    def test_ohne_rundung_und_grosser_ek(self):
        self.vorgabe.rundung_99 = False
        self.vorgabe.save()
        self.assertEqual(stufenpreis(self.kabel, 1), D("4.04"))
        self.kabel.ek_manuell = D("100")
        self.assertEqual(stufenpreis(self.kabel, 1), D("120.00"))  # Aufschlag liegt über dem Mindestbetrag

    def test_aus_und_fester_vk(self):
        self.vorgabe.mindest_rohertrag = D("0")
        self.vorgabe.rundung_99 = False
        self.vorgabe.save()
        self.assertEqual(stufenpreis(self.kabel, 1), D("1.25"))
        self.kabel.vk1 = D("2.00")
        self.assertEqual(stufenpreis(self.kabel, 1), D("2.00"))

    def test_preiseinheit(self):
        self.vorgabe.rundung_99 = False
        self.vorgabe.save()
        self.kabel.preiseinheit = 100  # VK je 100 Stück: 104 × 1,2 = 124,80 liegt über 104 + 3
        self.assertEqual(stufenpreis(self.kabel, 1), D("124.80"))

    def test_maske_kennt_mindestbetrag(self):
        from .forms import ArtikelForm
        self.assertIn('data-mindest="3', str(ArtikelForm(instance=self.kabel)["vk1"]))
