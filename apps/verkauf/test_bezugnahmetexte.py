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
        self.assertContains(r, '<option value="Ihre telefonische Bestellung">')
        self.assertNotContains(r, "Nur Einkauf")
        self.assertNotContains(r, "Rückgabe per Post")

    def test_alter_freitext_bleibt_waehlbar(self):
        self.b.bezugnahme = "Shop"
        self.b.save()
        r = self.client.get(reverse("verkauf:beleg", args=[self.b.pk]))
        self.assertContains(r, 'name="bezugnahme" value="Shop"')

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

    def test_satz_ohne_datum_nimmt_das_belegdatum(self):
        self.b.bezugnahme, self.b.belegdatum = "Ihre telefonische Bestellung", date(2026, 12, 2)
        self.assertEqual(self.b.bezugnahme_satz, "Ihre telefonische Bestellung vom 02.12.2026")
        self.b.referenz = "123456"
        self.assertEqual(self.b.bezugnahme_satz, "Ihre telefonische Bestellung 123456 vom 02.12.2026")
        self.b.referenz_vom = date(2026, 11, 30)  # „vom“ des Kunden geht vor
        self.assertEqual(self.b.bezugnahme_satz, "Ihre telefonische Bestellung 123456 vom 30.11.2026")

    def test_rechnung_nennt_das_datum_der_bestellung(self):
        Beleg.objects.filter(pk=self.b.pk).update(belegdatum=date(2026, 11, 20), bezugnahme="Ihre telefonische Bestellung")
        self.b.refresh_from_db()
        re = self.b.folgebeleg_erzeugen(art=Belegart.RECHNUNG)
        re = Beleg.objects.get(pk=re.pk)
        self.assertEqual(re.art, Belegart.RECHNUNG)
        self.assertEqual(re.bezugnahme_satz, "Ihre telefonische Bestellung vom 20.11.2026")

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


@override_settings(SECURE_SSL_REDIRECT=False)
class BezugnahmeVorgabenTest(TestCase):
    """Vorgaben je Belegart, letzter Beleg des Kunden, Anfrage → Bestellung → Rechnung (Wunsch des Nutzers 02.12.2026)."""

    def setUp(self):
        from apps.stammdaten.models import Artikel, Steuersatz
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.kunde = Kunde.objects.create(nummer="1000", name1="Muster GmbH", ort="Solingen")
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.leistung = Artikel.objects.create(nummer="L1", bezeichnung="Arbeit", typ="L", steuersatz=st)

    def neu(self, art):
        self.client.post(reverse("verkauf:beleg_neu", args=[self.kunde.pk]), {"art": art})
        return Beleg.objects.filter(art=art).latest("pk")

    def test_vorgaben_aus_der_migration(self):
        self.assertEqual(Bezugnahmetext.vorgabe(Belegart.ANGEBOT), "Ihre telefonische Anfrage")
        self.assertEqual(Bezugnahmetext.vorgabe(Belegart.AUFTRAG), "Ihre telefonische Bestellung")
        self.assertEqual(Bezugnahmetext.vorgabe("werkstatt"), "Ihre telefonische Reklamation")
        self.assertEqual(Bezugnahmetext.vorgabe(Belegart.RECHNUNG), "")

    def test_neuer_beleg_bekommt_vorgabe_dann_den_letzten_text_des_kunden(self):
        an = self.neu(Belegart.ANGEBOT)
        self.assertEqual(an.bezugnahme, "Ihre telefonische Anfrage")
        au = self.neu(Belegart.AUFTRAG)
        self.assertEqual(au.bezugnahme, "Ihre telefonische Bestellung")
        Beleg.objects.filter(pk=au.pk).update(bezugnahme="Ihre persönliche Bestellung")
        self.assertEqual(self.neu(Belegart.AUFTRAG).bezugnahme, "Ihre persönliche Bestellung")
        self.assertEqual(self.neu(Belegart.ANGEBOT).bezugnahme, "Ihre telefonische Anfrage")  # je Belegart getrennt
        anderer = Kunde.objects.create(nummer="1001", name1="Andere")
        self.client.post(reverse("verkauf:beleg_neu", args=[anderer.pk]), {"art": Belegart.AUFTRAG})
        self.assertEqual(Beleg.objects.filter(kunde=anderer).get().bezugnahme, "Ihre telefonische Bestellung")

    def test_vorgabe_haekchen_nur_einmal_je_belegart(self):
        neu = Bezugnahmetext.objects.create(nummer=40, text="Ihre Messe-Anfrage", standard_angebot=True)
        self.assertEqual(Bezugnahmetext.objects.filter(standard_angebot=True).get(), neu)
        self.assertEqual(Bezugnahmetext.vorgabe(Belegart.ANGEBOT), "Ihre Messe-Anfrage")
        self.assertEqual(Bezugnahmetext.vorgabe(Belegart.AUFTRAG), "Ihre telefonische Bestellung")  # andere Vorgabe bleibt

    def test_freitext_wird_gespeichert(self):
        an = self.neu(Belegart.ANGEBOT)
        self.client.post(reverse("verkauf:beleg_kopf", args=[an.pk]), {"bezugnahme": "Ihr Anruf am Samstag"})
        an.refresh_from_db()
        self.assertEqual(an.bezugnahme, "Ihr Anruf am Samstag")
        r = self.client.get(reverse("verkauf:beleg", args=[an.pk]))
        self.assertContains(r, 'value="Ihr Anruf am Samstag"')
        self.assertContains(r, '<option value="Ihre telefonische Anfrage">')

    def test_folgetext(self):
        self.assertEqual(Bezugnahmetext.folgetext("Ihre telefonische Anfrage", Belegart.AUFTRAG), "Ihre telefonische Bestellung")
        self.assertEqual(Bezugnahmetext.folgetext("ihre persönliche anfrage", Belegart.RECHNUNG), "Ihre persönliche Bestellung")
        self.assertEqual(Bezugnahmetext.folgetext("Ihre telefonische Anfrage", Belegart.ANGEBOT), "Ihre telefonische Anfrage")
        self.assertEqual(Bezugnahmetext.folgetext("Ihre telefonische Bestellung", Belegart.RECHNUNG), "Ihre telefonische Bestellung")
        self.assertEqual(Bezugnahmetext.folgetext("Freitext", Belegart.AUFTRAG), "Freitext")

    def test_angebot_wird_bestellung_wird_rechnung(self):
        an = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=self.kunde, bezugnahme="Ihre telefonische Anfrage")
        Position.objects.create(beleg=an, artikel=self.leistung, typ="L", bezeichnung="Arbeit", menge=Decimal("1"), einzelpreis=Decimal("10"))
        an.berechne()
        au = an.folgebeleg_erzeugen()
        self.assertEqual((au.art, au.bezugnahme), (Belegart.AUFTRAG, "Ihre telefonische Bestellung"))
        re = au.folgebeleg_erzeugen(art=Belegart.RECHNUNG)
        self.assertEqual((re.art, re.bezugnahme), (Belegart.RECHNUNG, "Ihre telefonische Bestellung"))

    def test_kopie_angebot_als_bestellung(self):
        an = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=self.kunde, bezugnahme="Ihre schriftliche Anfrage")
        Position.objects.create(beleg=an, artikel=self.leistung, typ="L", bezeichnung="Arbeit", menge=Decimal("1"), einzelpreis=Decimal("10"))
        au = an.kopieren_als(Belegart.AUFTRAG)
        self.assertEqual(au.bezugnahme, "Ihre schriftliche Bestellung")

    def test_werkstatt_rechnung(self):
        from apps.werkstatt import services
        r = services.annehmen(self.m, self.kunde, "Notebook", "startet nicht")
        services.position_hinzufuegen(r, "A", "Arbeitszeit", Decimal("1"), Decimal("50"))
        re = services.rechnung_erzeugen(r)
        self.assertEqual(re.bezugnahme, "Ihre telefonische Reklamation")
        Beleg.objects.filter(pk=re.pk).update(bezugnahme="Ihre persönliche Reklamation")
        r2 = services.annehmen(self.m, self.kunde, "PC", "laut")
        services.position_hinzufuegen(r2, "A", "Arbeitszeit", Decimal("1"), Decimal("50"))
        self.assertEqual(services.rechnung_erzeugen(r2).bezugnahme, "Ihre persönliche Reklamation")
