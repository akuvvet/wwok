"""Rufnummern per Mausklick wählen (tel:-Links)."""
from django.contrib.auth import get_user_model
from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.kern.models import Mandant
from apps.kern.templatetags.telefon import waehlnummer
from apps.stammdaten.models import Ansprechpartner, Kunde, Lieferant


class WaehlnummerTests(SimpleTestCase):
    def test_schreibweisen(self):
        for eingabe, erwartet in [
            ("0221 / 12 34-56", "0221123456"), ("+49 (0)221 / 12 34-567", "02211234567"), ("+49 221 1234", "02211234"),
            ("0049 221 1234", "02211234"), ("0049 (0) 221 1234", "02211234"), ("(0221) 1234", "02211234"),
            ("+43 1 234567", "00431234567"), ("0043 1 234567", "00431234567"), ("110", "110"),
        ]:
            with self.subTest(eingabe):
                self.assertEqual(waehlnummer(eingabe), erwartet)

    def test_durchwahl(self):
        self.assertEqual(waehlnummer("0221 1234", "56"), "0221123456")

    def test_keine_eindeutige_nummer(self):
        for eingabe in ("", None, "–", "12", "0221 1234 Herr Muster", "0221 123456 / 0171 1234567", "*21*0171#"):
            with self.subTest(eingabe):
                self.assertEqual(waehlnummer(eingabe), "")

    def test_ausgabe_ist_maskiert(self):
        vorlage = Template("{% load telefon %}{{ t|anrufen }}")
        self.assertEqual(vorlage.render(Context({"t": "<b>x</b>"})), "&lt;b&gt;x&lt;/b&gt;")
        self.assertEqual(vorlage.render(Context({"t": ""})), "")


class AnrufenAnsichtenTests(TestCase):
    def setUp(self):
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.kunde = Kunde.objects.create(nummer="10001", name1="Muster GmbH", telefon="+49 (0)221 / 12 34")
        self.lieferant = Lieferant.objects.create(nummer="70001", name1="Großhandel AG", telefon="0212 998877")
        # Zweiter Treffer: bei nur einem leitet die Suche direkt auf die Seite weiter
        Kunde.objects.create(nummer="10002", name1="Muster Zwei")
        Lieferant.objects.create(nummer="70002", name1="Großhandel Zwei")
        Ansprechpartner.objects.create(kunde=self.kunde, vorname="Sabine", nachname="Beispiel", telefon="0221 555", durchwahl="12",
                                       mobil="0176 55 44 33")
        self.client.force_login(get_user_model().objects.create_user("anna", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()

    def test_kundenseite(self):
        r = self.client.get(reverse("verkauf:kunde", args=[self.kunde.pk]))
        self.assertContains(r, 'href="tel:02211234"')
        self.assertContains(r, 'href="tel:022155512"')
        self.assertContains(r, "0221 555-12</a>")
        self.assertContains(r, 'href="tel:0176554433"')

    def test_kundenseite_ohne_nummer(self):
        Kunde.objects.filter(pk=self.kunde.pk).update(telefon="")
        self.assertContains(self.client.get(reverse("verkauf:kunde", args=[self.kunde.pk])), "Tel. –")

    def test_kundensuche(self):
        self.assertContains(self.client.get(reverse("verkauf:start"), {"q": "Muster"}), 'href="tel:02211234"')

    def test_lieferant(self):
        self.assertContains(self.client.get(reverse("einkauf:lieferant", args=[self.lieferant.pk])), 'href="tel:0212998877"')
        self.assertContains(self.client.get(reverse("einkauf:lieferanten"), {"q": "Großhandel"}), 'href="tel:0212998877"')
