"""Bezugnahmetexte wie in Mention (Wunsch des Nutzers 02.12.2026): Stammtabelle mit Häkchen Verkauf/Einkauf, Auswahl am Beleg,
im Druck über dem Positionskopf „Ihre telefonische Bestellung 4711 vom 01.12.2026“."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde

from . import pdf
from .models import Beleg, Belegart, Bezugnahmetext, Position


def pdf_texte(beleg) -> list:
    """Alle Absätze, die das PDF druckt, in Reihenfolge."""
    texte, echt = [], pdf.absatz

    def merken(text, stil):
        texte.append(str(text))
        return echt(text, stil)
    with mock.patch.object(pdf, "absatz", merken):
        pdf.beleg_pdf(beleg)
    return texte


@override_settings(SECURE_SSL_REDIRECT=False)
class BezugnahmetexteTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.kunde = Kunde.objects.create(nummer="1000", name1="Muster GmbH", ort="Solingen")
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.b = Beleg.objects.create(mandant=self.m, art=Belegart.AUFTRAG, kunde=self.kunde)
        Position.objects.create(beleg=self.b, bezeichnung="Dienst", einzelpreis=Decimal("10"))

    def test_startbestand_aus_mention(self):
        self.assertEqual(Bezugnahmetext.objects.count(), 14)
        t = Bezugnahmetext.objects.get(nummer=11)
        self.assertEqual((t.text, t.verkauf, t.einkauf, t.verwendung), ("Ihre telefonische Bestellung", True, False, "Verkauf"))
        self.assertEqual(Bezugnahmetext.objects.get(nummer=16).verwendung, "Beide")

    def test_auswahl_im_beleg_nur_verkauf_und_aktiv(self):
        Bezugnahmetext.objects.create(nummer=30, text="Nur Einkauf", verkauf=False, einkauf=True)
        Bezugnahmetext.objects.filter(nummer=13).update(aktiv=False)
        r = self.client.get(reverse("verkauf:beleg", args=[self.b.pk]))
        self.assertContains(r, "<option>Ihre telefonische Bestellung</option>", html=True)
        self.assertNotContains(r, "Nur Einkauf")
        self.assertNotContains(r, "Rückgabe per Post")

    def test_alter_freitext_bleibt_waehlbar(self):
        self.b.bezugnahme = "Shop"
        self.b.save()
        r = self.client.get(reverse("verkauf:beleg", args=[self.b.pk]))
        self.assertContains(r, "<option selected>Shop</option>", html=True)

    def test_speichern_und_satz_ueber_den_positionen(self):
        self.client.post(reverse("verkauf:beleg_kopf", args=[self.b.pk]), {
            "bezugnahme": "Ihre telefonische Bestellung", "referenz": "4711", "referenz_vom": "2026-12-01"})
        self.b.refresh_from_db()
        self.assertEqual((self.b.referenz, self.b.referenz_vom), ("4711", date(2026, 12, 1)))
        self.assertEqual(self.b.bezugnahme_satz, "Ihre telefonische Bestellung 4711 vom 01.12.2026")
        texte = pdf_texte(self.b)
        satz = texte.index("Ihre telefonische Bestellung 4711 vom 01.12.2026")
        self.assertEqual(texte[satz + 1], "Pos.")  # direkt über dem Positionskopf
        self.assertNotIn("Ihre Referenz", texte)  # steht schon im Satz
        self.assertNotIn("Bezugnahme", texte)

    def test_satz_ohne_referenz_oder_datum(self):
        self.b.bezugnahme = "Ihre Online-Bestellung"
        self.assertEqual(self.b.bezugnahme_satz, "Ihre Online-Bestellung")
        self.b.referenz = "A-1"
        self.assertEqual(self.b.bezugnahme_satz, "Ihre Online-Bestellung A-1")

    def test_ohne_bezugnahme_bleibt_referenz_im_kopf(self):
        self.b.referenz, self.b.referenz_vom = "4711", date(2026, 12, 1)
        self.b.save()
        self.assertEqual(self.b.bezugnahme_satz, "")
        self.assertIn("4711 vom 01.12.2026", pdf_texte(self.b))

    def test_folgebeleg_uebernimmt_datum(self):
        self.b.bezugnahme, self.b.referenz, self.b.referenz_vom = "Ihre telefonische Bestellung", "4711", date(2026, 12, 1)
        self.b.save()
        an = self.b.kopieren_als(Belegart.ANGEBOT)
        self.assertEqual((an.referenz, an.referenz_vom), ("4711", date(2026, 12, 1)))

    def test_einkauf_bestellung_bietet_einkaufstexte(self):
        from apps.einkauf.models import Bestellung
        from apps.stammdaten.models import Lieferant
        Bezugnahmetext.objects.create(nummer=31, text="Ihr Angebot", verkauf=False, einkauf=True)
        lief = Lieferant.objects.create(nummer="70000", name1="Großhandel")
        b = Bestellung.objects.create(mandant=self.m, lieferant=lief)
        r = self.client.get(reverse("einkauf:bestellung", args=[b.pk]))
        self.assertContains(r, '<option value="Ihr Angebot">', html=False)
        self.assertContains(r, '<option value="Ihre schriftliche Anfrage">')  # „Beide“
        self.assertNotContains(r, 'value="Ihre telefonische Bestellung"')
