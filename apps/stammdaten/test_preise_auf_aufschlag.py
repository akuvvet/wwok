"""Befehl preise_auf_aufschlag (Entscheidung des Nutzers 02.12.2026): EK aus der Preisliste, VK per Aufschlag."""
import os
import tempfile
from decimal import Decimal as D
from io import StringIO

from django.core.management import call_command
from django.test import TestCase

from apps.kern.models import Mandant

from .models import (Artikel, ArtikelLieferant, ArtikelMandant, Artikeltyp, EkHerkunft, GruppenKomponente, Lieferant,
                     PreisVorgabe, Steuersatz)


class PreiseAufAufschlagTest(TestCase):
    def setUp(self):
        st = Steuersatz.objects.get(nummer=1)
        PreisVorgabe.objects.all().delete()
        PreisVorgabe.objects.create(aufschlag_vk1=D("20"), aufschlag_vk2=D("15"), aufschlag_vk3=D("12"))
        self.kosatec = Lieferant.objects.create(nummer="L1", name1="KOSATEC", kurzname="KOSATEC")
        # wie CD972AE: alter manueller EK und feste VKs aus Mention, die Preisliste kennt den Artikel günstiger
        self.tinte = Artikel.objects.create(nummer="21248", herstellernummer="CD972AE", bezeichnung="Tinte HP 920 Cyan",
                                            steuersatz=st, ek_manuell=D("24.71"), vk1=D("41.20"), vk2=D("41.20"), vk3=D("30.90"))
        ArtikelLieferant.objects.create(artikel=self.tinte, lieferant=self.kosatec, bestellnummer="K-1", ek=D("18.89"))
        # ohne Preisliste, nur alter manueller EK
        self.maus = Artikel.objects.create(nummer="M1", bezeichnung="Maus", steuersatz=st, ek_manuell=D("10"), vk1=D("30"))
        # ganz ohne EK: der feste VK muss bleiben
        self.kabel = Artikel.objects.create(nummer="K1", bezeichnung="Kabel", steuersatz=st, vk1=D("5"))
        # Leistung: immer fest
        self.dienst = Artikel.objects.create(nummer="D1", bezeichnung="Einrichtung", typ=Artikeltyp.L, steuersatz=st,
                                             kosten=D("10"), vk1=D("49"))
        # G-Artikel mit festem VK, EK aus den Komponenten
        self.pc = Artikel.objects.create(nummer="PC1", bezeichnung="PC", typ=Artikeltyp.G, steuersatz=st, vk1=D("999"))
        GruppenKomponente.objects.create(gruppe=self.pc, komponente=self.maus, menge=D("2"))
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        ArtikelMandant.objects.create(artikel=self.tinte, mandant=m, vk_fix1=True)
        self.liste = os.path.join(tempfile.mkdtemp(), "liste.csv")

    def lauf(self, *argumente):
        aus = StringIO()
        call_command("preise_auf_aufschlag", "--liste", self.liste, *argumente, stdout=aus)
        return aus.getvalue()

    def frisch(self, a):
        return Artikel.objects.get(pk=a.pk)

    def test_vorschau_aendert_nichts_und_zeigt_liste(self):
        text = self.lauf()
        self.assertIn("VORSCHAU", text)
        self.assertEqual(self.frisch(self.tinte).vk1, D("41.20"))
        self.assertIsNone(self.frisch(self.tinte).durchschnitts_ek)
        inhalt = open(self.liste, encoding="utf-8-sig").read()
        self.assertIn("21248;CD972AE;Tinte HP 920 Cyan;18,89;18,89;Preisimport;41,20;22,67;41,20;21,89;30,90;21,89;-45,0 %", inhalt)  # VK2/VK3: Mindest-Rohertrag 3 € über EK

    def test_ausfuehren(self):
        text = self.lauf("--ausfuehren")
        self.assertIn("GESPEICHERT", text)
        tinte = self.frisch(self.tinte)
        self.assertEqual((tinte.durchschnitts_ek, tinte.ek_herkunft), (D("18.89"), EkHerkunft.IMPORT))
        self.assertEqual((tinte.vk1, tinte.vk2, tinte.vk3), (None, None, None))  # folgt jetzt EK + Aufschlag
        from .preise import stufenpreis
        self.assertEqual(stufenpreis(tinte, 1), D("22.67"))
        self.assertIsNone(self.frisch(self.maus).vk1)  # alter manueller EK: ohne --nur-preisliste auch umgestellt
        self.assertEqual(self.frisch(self.kabel).vk1, D("5"))  # kein EK: fester VK bleibt
        self.assertEqual(self.frisch(self.dienst).vk1, D("49"))  # Leistung bleibt fest
        self.assertEqual(self.frisch(self.pc).vk1, D("999"))  # Gruppe nur mit --mit-gruppen
        self.assertFalse(ArtikelMandant.objects.get(artikel=self.tinte).vk_fix1)

    def test_mit_gruppen(self):
        self.lauf("--ausfuehren", "--mit-gruppen")
        self.assertIsNone(self.frisch(self.pc).vk1)  # EK = Summe der Komponenten (2 × 10) + 20 %

    def test_nur_preisliste(self):
        self.lauf("--ausfuehren", "--nur-preisliste")
        self.assertIsNone(self.frisch(self.tinte).vk1)
        self.assertEqual(self.frisch(self.maus).vk1, D("30"))  # EK nur manuell: bleibt fest
