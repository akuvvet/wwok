"""Wunsch des Nutzers 02.12.2026: Wird der EK eines Artikels nicht über den Preisimport aktualisiert, steht er rot da
(Lagerübersicht, Artikeldetail, Artikelmaske)."""
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.kern.models import Mandant

from .models import Artikel, ArtikelLieferant, Artikeltyp, EkHerkunft, Lieferant, Steuersatz, ek_ohne_import


class EkRotTest(TestCase):
    def setUp(self):
        st = Steuersatz.objects.get(nummer=1)
        self.kosatec = Lieferant.objects.create(nummer="L1", name1="KOSATEC", kurzname="KOSATEC")
        self.manuell = Artikel.objects.create(nummer="M1", bezeichnung="Lizenz", steuersatz=st, ek_manuell=D("10"))
        self.liste = Artikel.objects.create(nummer="P1", bezeichnung="Kabel", steuersatz=st)
        ArtikelLieferant.objects.create(artikel=self.liste, lieferant=self.kosatec, bestellnummer="K-1", ek=D("1.04"))
        self.alt = Artikel.objects.create(nummer="I1", bezeichnung="Tinte", steuersatz=st, durchschnitts_ek=D("24.71"),
                                          ek_herkunft=EkHerkunft.IMPORT)  # übernommen, aber in keiner Preisliste mehr
        self.leistung = Artikel.objects.create(nummer="L1", bezeichnung="Montage", typ=Artikeltyp.L, steuersatz=st, kosten=D("5"))

    def test_regel(self):
        self.assertIn("nicht über den Preisimport", ek_ohne_import(self.manuell, "manuell"))
        self.assertEqual(ek_ohne_import(self.liste, "Preisliste KOSATEC"), "")
        self.assertIn("keiner Lieferanten-Preisliste", ek_ohne_import(self.alt, "Preisimport"))
        ArtikelLieferant.objects.create(artikel=self.alt, lieferant=self.kosatec, bestellnummer="K-2", ek=D("18.89"))
        self.assertEqual(ek_ohne_import(self.alt, "Preisimport"), "")  # der Zeitplan „Günstigster EK“ hält ihn aktuell
        self.assertEqual(ek_ohne_import(self.leistung, "Kosten der Leistung"), "")

    def test_ohne_lieferantenupdate_nicht_rot(self):
        # Wunsch des Nutzers 06.12.2026: bewusst ohne Lieferantenpreise (z. B. Windows) – kein Warnrot
        for a in (self.manuell, self.alt):
            a.ohne_lieferantenupdate = True
            a.save()
        self.assertEqual(ek_ohne_import(self.manuell, "manuell"), "")
        self.assertEqual(ek_ohne_import(self.alt, "Preisimport"), "")
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()
        liste = self.client.get(reverse("lager:uebersicht")).content.decode()
        self.assertNotIn('class="gefahr-text">10,00', liste)

    def test_nicht_aktiv_nicht_rot_ausser_in_gruppe(self):
        # Entscheidung des Nutzers 08.12.2026: erledigter (nicht aktiver) Artikel wird nicht mehr gemeldet, außer er steckt in einer Gruppe
        from .models import GruppenKomponente
        self.alt.nicht_aktiv = True
        self.alt.save()
        self.assertEqual(ek_ohne_import(self.alt, "Preisimport"), "")
        pc = Artikel.objects.create(nummer="G1", bezeichnung="PC", typ=Artikeltyp.G, steuersatz=self.alt.steuersatz)
        GruppenKomponente.objects.create(gruppe=pc, komponente=self.alt)
        self.assertIn("keiner Lieferanten-Preisliste", ek_ohne_import(self.alt, "Preisimport"))
        pc.nicht_aktiv = True
        pc.save()
        self.assertEqual(ek_ohne_import(self.alt, "Preisimport"), "")

    def test_anzeige(self):
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()
        liste = self.client.get(reverse("lager:uebersicht")).content.decode()
        self.assertEqual(liste.count('class="gefahr-text">10,00'), 1)  # M1 rot
        self.assertEqual(liste.count('class="gefahr-text">24,71'), 1)  # I1 rot
        self.assertNotIn('class="gefahr-text">1,04', liste)  # P1 aus der Preisliste: normal
        detail = self.client.get(reverse("lager:artikel", args=[self.manuell.pk])).content.decode()
        self.assertIn('<strong class="gefahr-text"', detail)
        self.assertNotIn('<strong class="gefahr-text"', self.client.get(reverse("lager:artikel", args=[self.liste.pk])).content.decode())
        maske = self.client.get(reverse("stammdaten:artikel_bearbeiten", args=[self.manuell.pk])).content.decode()
        self.assertIn('<small class="gefahr-text">Aktueller EK: 10,00', maske)
        maske = self.client.get(reverse("stammdaten:artikel_bearbeiten", args=[self.liste.pk])).content.decode()
        self.assertNotIn('<small class="gefahr-text">Aktueller EK', maske)


class VkAnzeigeTest(TestCase):
    """Hinweis des Nutzers 02.12.2026: Nach der Umstellung auf „Aufschlag fix“ zeigte Artikel & Bestand keinen VK3 – angezeigt
    wird jetzt der wirksame VK (fest oder aus EK + Aufschlag)."""

    def test_liste_und_verwaltung_zeigen_vk_aus_aufschlag(self):
        from .models import PreisVorgabe
        PreisVorgabe.objects.all().delete()
        PreisVorgabe.objects.create(aufschlag_vk1=D("20"), aufschlag_vk3=D("50"), mindest_rohertrag=0)
        st = Steuersatz.objects.get(nummer=1)
        Artikel.objects.create(nummer="A1", bezeichnung="Maus", steuersatz=st, ek_manuell=D("10"))  # VK3 = 15,00
        Artikel.objects.create(nummer="A2", bezeichnung="Tastatur", steuersatz=st, ek_manuell=D("10"), vk3=D("17.77"))
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", standard_vk=3)
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()
        liste = self.client.get(reverse("lager:uebersicht")).content.decode()
        self.assertIn("15,00", liste)
        self.assertIn("17,77", liste)
        verwaltung = self.client.get("/verwaltung/stammdaten/artikel/").content.decode()
        self.assertIn("15,00", verwaltung)
