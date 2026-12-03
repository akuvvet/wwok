"""Wunsch des Nutzers 03.12.2026: Jeden Beleg als Angebot zu einem anderen Mandanten kopieren, und innerhalb eines Mandanten zu
einem anderen Kunden. Der Ursprung bleibt unverändert, die Kopie ist ein neues, nicht gespeichertes Angebot."""
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Ansprechpartner, Artikel, Kunde, Steuersatz

from .models import Beleg, Belegart, Position


@override_settings(SECURE_SSL_REDIRECT=False)
class KopierenZuTest(TestCase):
    def setUp(self):
        self.okay = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.alt = Kunde.objects.create(nummer="1000", name1="Alt GmbH", ort="Solingen")
        self.neu = Kunde.objects.create(nummer="2000", name1="Neu AG", strasse="Weg 1", plz="42651", ort="Solingen")
        Ansprechpartner.objects.create(kunde=self.neu, vorname="Eva", nachname="Neu", hauptkontakt=True)
        st = Steuersatz.objects.get(nummer=1)
        self.maus = Artikel.objects.create(nummer="M1", bezeichnung="Maus", steuersatz=st, vk1=D("10"))
        self.re = Beleg.objects.create(mandant=self.okay, art=Belegart.RECHNUNG, kunde=self.alt, nummer="RE-1",
                                       rechnungsanschrift="Alt GmbH\nSolingen", vortext="Vielen Dank", rabatt_prozent=D("5"))
        Position.objects.create(beleg=self.re, artikel=self.maus, bezeichnung="Maus Spezial", menge=D("3"), einzelpreis=D("12.50"),
                                rabatt_prozent=D("10"), zusatztext="schwarz")
        self.re.berechne()
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.okay.pk
        s.save()

    def kopieren(self, mandant, kunde):
        return self.client.post(reverse("verkauf:beleg_kopieren_zu", args=[self.re.pk]),
                                {"mandant": mandant.pk, "kundennummer": kunde.nummer})

    def test_zu_anderem_mandanten(self):
        r = self.kopieren(self.zone, self.alt)
        an = Beleg.objects.get(art=Belegart.ANGEBOT)
        self.assertRedirects(r, reverse("verkauf:beleg", args=[an.pk]), fetch_redirect_response=False)
        self.assertEqual((an.mandant, an.kunde, an.vorlaeufig, an.nummer or ""), (self.zone, self.alt, True, ""))
        self.assertIsNone(an.vorgaenger_id)
        self.assertEqual((an.vortext, an.rabatt_prozent, an.rechnungsanschrift), ("Vielen Dank", D("5"), "Alt GmbH\nSolingen"))
        p = an.positionen.get()
        self.assertEqual((p.bezeichnung, p.menge, p.einzelpreis, p.rabatt_prozent, p.zusatztext, p.quellposition_id),
                         ("Maus Spezial", D("3"), D("12.50"), D("10"), "schwarz", None))
        self.assertEqual(an.summe_netto, self.re.summe_netto)
        self.assertEqual(self.client.session["mandant_id"], self.zone.pk)  # gleich beim Ziel-Mandanten weiterarbeiten
        self.re.refresh_from_db()
        self.assertEqual(self.re.positionen.count(), 1)
        self.assertEqual(Beleg.objects.filter(mandant=self.okay).count(), 1)

    def test_zu_anderem_kunden_im_selben_mandanten(self):
        self.kopieren(self.okay, self.neu)
        an = Beleg.objects.get(art=Belegart.ANGEBOT)
        self.assertEqual((an.mandant, an.kunde), (self.okay, self.neu))
        self.assertIn("Neu AG", an.rechnungsanschrift)
        self.assertEqual(an.ansprechpartner.nachname, "Neu")
        self.assertEqual(self.client.session["mandant_id"], self.okay.pk)

    def test_fehlerfaelle(self):
        r = self.kopieren(self.okay, self.alt)  # derselbe Kunde im selben Mandanten: dafür gibt es „Kopieren als …“
        self.assertContains(r, "anderen Kunden oder Mandanten")
        r = self.client.post(reverse("verkauf:beleg_kopieren_zu", args=[self.re.pk]), {"mandant": self.zone.pk, "kundennummer": "999"})
        self.assertContains(r, "nicht gefunden")
        Kunde.objects.filter(pk=self.neu.pk).update(gesperrt=True)
        self.assertContains(self.kopieren(self.okay, self.neu), "gesperrt")
        self.assertFalse(Beleg.objects.filter(art=Belegart.ANGEBOT).exists())

    def test_menue_und_seite(self):
        self.assertContains(self.client.get(reverse("verkauf:beleg", args=[self.re.pk])), "Als Angebot zu anderem Kunden/Mandanten")
        seite = self.client.get(reverse("verkauf:beleg_kopieren_zu", args=[self.re.pk]))
        self.assertContains(seite, "ZONE – ZONE Handel")
        self.assertContains(seite, 'value="1000"')
