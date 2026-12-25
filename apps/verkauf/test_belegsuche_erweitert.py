"""Erweiterte Suche in „Alle Belege“ (Wunsch des Nutzers 25.12.2026, Vorbild Mention-Belegsuche): Seriennummer,
Sendungsnummer, Referenz, Kategorie, Hersteller, Bearbeiter, Zahlungsbedingung, Datumsart und „ohne Storno“."""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.kern.models import Mandant
from apps.lager.models import Seriennummer
from apps.stammdaten.models import Artikel, Hersteller, Kategorie, Kunde, Steuersatz, Zahlungsbedingung

from .belegauswahl import filtern
from .models import Beleg, Belegart, Position, Versand


class BelegsucheErweitertTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.fremd = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        st = Steuersatz.objects.get_or_create(bezeichnung="19", defaults={"prozent": D("19")})[0]
        self.kunde = Kunde.objects.create(nummer="1000", name1="Muster GmbH")
        self.laptop = Artikel.objects.create(steuersatz=st, nummer="NB1", bezeichnung="Notebook",
                                             kategorie=Kategorie.objects.create(name="Notebooks"),
                                             hersteller=Hersteller.objects.create(name="Lenovo"))
        self.maus = Artikel.objects.create(steuersatz=st, nummer="M1", bezeichnung="Maus")
        self.chef = get_user_model().objects.create_superuser("chef", password="x" * 14)
        self.client.force_login(self.chef)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def beleg(self, nummer, artikel, mandant=None, **kopf):
        kopf.setdefault("art", Belegart.RECHNUNG)
        b = Beleg.objects.create(mandant=mandant or self.m, kunde=self.kunde, nummer=nummer, **kopf)
        Position.objects.create(beleg=b, pos=1, bezeichnung=artikel.bezeichnung, artikel=artikel, menge=D("1"),
                                einzelpreis=D("10"), steuer_prozent=D("19"))
        return b

    def nummern(self, **parameter):
        return sorted(b.nummer for b in filtern(self.m, {"status": "", **parameter})["liste"])

    def test_textfelder(self):
        a = self.beleg("RE1", self.laptop, referenz="PO-4711")
        b = self.beleg("RE2", self.maus)
        Seriennummer.objects.create(mandant=self.m, artikel=self.laptop, nummer="SN-ABC-1", position=a.positionen.get())
        Versand.objects.create(beleg=b, dienst="dhl", sendungsnummer="00340434", versendet_am=date(2026, 12, 1))
        self.beleg("RE9", self.laptop, mandant=self.fremd, referenz="PO-4711")
        self.assertEqual(self.nummern(seriennr="abc"), ["RE1"])
        self.assertEqual(self.nummern(sendung="0434"), ["RE2"])
        self.assertEqual(self.nummern(referenz="4711"), ["RE1"])
        self.assertEqual(self.nummern(kategorie="notebook"), ["RE1"])
        self.assertEqual(self.nummern(hersteller="leno"), ["RE1"])
        self.assertEqual(self.nummern(artikel="M1"), ["RE2"])
        self.assertEqual(self.nummern(hersteller="leno", artikel="M1"), [])  # Felder schränken gemeinsam ein

    def test_bearbeiter_zahlungsbedingung_datumsart(self):
        zb = Zahlungsbedingung.objects.create(bezeichnung="ES 14 Tage", tage_netto=14, tage_mahnung=15)
        self.beleg("RE1", self.maus, bearbeiter=self.chef, zahlungsbedingung=zb, belegdatum=date(2026, 1, 5),
                   liefertermin=date(2026, 6, 1))
        self.beleg("RE2", self.maus, belegdatum=date(2026, 6, 1))
        self.assertEqual(self.nummern(bearbeiter=str(self.chef.pk)), ["RE1"])
        self.assertEqual(self.nummern(zb=str(zb.pk)), ["RE1"])
        self.assertEqual(self.nummern(von="2026-05-01", bis="2026-06-30"), ["RE2"])
        self.assertEqual(self.nummern(von="2026-05-01", bis="2026-06-30", datumsart="termin"), ["RE1"])
        self.assertEqual(self.nummern(bearbeiter="x", datumsart="quatsch"), ["RE1", "RE2"])  # ungültig = ohne Filter

    def test_ohne_storno(self):
        pf = self.beleg("PF1", self.maus, art=Belegart.PROFORMA)
        self.beleg("SP1", self.maus, art=Belegart.PROFORMA_STORNO, vorgaenger=pf)
        self.beleg("PF2", self.maus, art=Belegart.PROFORMA)
        self.assertEqual(self.nummern(), ["PF1", "PF2", "SP1"])
        self.assertEqual(self.nummern(ohne_storno="1"), ["PF2"])

    def test_seite(self):
        self.beleg("RE1", self.laptop)
        r = self.client.get(reverse("verkauf:belege"), {"hersteller": "lenovo", "status": ""})
        self.assertContains(r, "Erweiterte Suche")
        self.assertContains(r, "(1 aktiv)")
        self.assertContains(r, 'name="seriennr"')
        self.assertContains(r, "RE1")
        leer = self.client.get(reverse("verkauf:belege"), {"hersteller": "gibtsnicht", "status": ""})
        self.assertNotContains(leer, ">RE1<")
