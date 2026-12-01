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
