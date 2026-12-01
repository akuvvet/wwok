from decimal import Decimal
from io import StringIO

from django.core.management import CommandError, call_command
from django.test import TestCase

from apps.kern.models import Mandant
from apps.lager.models import Bewegungsart, Lagerbewegung
from apps.stammdaten.models import Artikel, ArtikelMandant, Kunde, Lieferant, Steuersatz, ArtikelLieferant
from apps.verkauf.models import Beleg, Belegart, Position


class ArtikelLoeschenTest(TestCase):
    """Auftrag des Nutzers 01.12.2026: Artikel spurlos löschen, aber nie aus Belegen heraus."""

    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.a = Artikel.objects.create(nummer="24148", bezeichnung="Weg damit", steuersatz=st)
        self.b = Artikel.objects.create(nummer="24103", bezeichnung="Auch weg", steuersatz=st)
        self.c = Artikel.objects.create(nummer="24999", bezeichnung="Im Beleg", steuersatz=st)
        ArtikelMandant.objects.create(artikel=self.a, mandant=self.m)
        lf = Lieferant.objects.create(nummer="L1", name1="API")
        ArtikelLieferant.objects.create(artikel=self.a, lieferant=lf, bestellnummer="X", ek=Decimal("1"))
        Lagerbewegung.objects.create(mandant=self.m, artikel=self.a, art=Bewegungsart.ANFANGSBESTAND, menge=Decimal("3"))
        kunde = Kunde.objects.create(nummer="1", name1="K")
        beleg = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=kunde, nummer="AN2026-00001")
        Position.objects.create(beleg=beleg, artikel=self.c, bezeichnung="x", menge=1, einzelpreis=Decimal("1"))

    def aufruf(self, *args):
        out = StringIO()
        call_command("artikel_loeschen", *args, stdout=out, stderr=StringIO())
        return out.getvalue()

    def test_vorschau_aendert_nichts(self):
        text = self.aufruf("24148", "24103")
        self.assertIn("Artikel 24148", text)
        self.assertIn("VORSCHAU", text)
        self.assertEqual(Artikel.objects.count(), 3)

    def test_loescht_spurlos(self):
        self.aufruf("24148,24103", "--ausfuehren", "--bestaetigung", "JA")
        self.assertFalse(Artikel.objects.filter(nummer__in=["24148", "24103"]).exists())
        self.assertFalse(ArtikelMandant.objects.exists())
        self.assertFalse(ArtikelLieferant.objects.exists())
        self.assertFalse(Lagerbewegung.objects.exists())
        self.assertTrue(Artikel.objects.filter(nummer="24999").exists())

    def test_artikel_im_beleg_verhindert_alles(self):
        with self.assertRaises(CommandError):
            self.aufruf("24148", "24999", "--ausfuehren", "--bestaetigung", "JA")
        self.assertEqual(Artikel.objects.count(), 3)
        err = StringIO()
        with self.assertRaises(CommandError):
            call_command("artikel_loeschen", "24999", stdout=StringIO(), stderr=err)
        self.assertIn("Beleg AN2026-00001", err.getvalue())

    def test_unbekannte_nummer(self):
        with self.assertRaisesMessage(CommandError, "24000"):
            self.aufruf("24148", "24000")
        self.assertEqual(Artikel.objects.count(), 3)

    def test_ohne_bestaetigung(self):
        with self.assertRaises(CommandError):
            self.aufruf("24148", "--ausfuehren")
        self.assertTrue(Artikel.objects.filter(nummer="24148").exists())
