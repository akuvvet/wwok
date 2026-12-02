"""Abgeschlossene Rechnung am Abschlusstag: Felder ohne Betrag in „Versand & Zahlung“ und „Texte & Notizen“ bleiben änderbar,
auch nach dem Versand; Beträge nie. Die archivierte E-Rechnung bleibt als frühere Fassung erhalten (Entscheidung des Nutzers 02.12.2026)."""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde, Zahlungsbedingung

from .models import Beleg, Belegart, ERechnungArchiv, ERechnungArchivAlt, Position
from .zugferd import beleg_pdf_mit_xml


@override_settings(SECURE_SSL_REDIRECT=False)
class AbschlusstagTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", strasse="Weg 1", plz="42651", ort="Solingen",
                                        ust_id="DE123456789", iban="DE02120300000000202051", email="info@okay.test", telefon="0212 1")
        self.k = Kunde.objects.create(nummer="1", name1="Muster GmbH", strasse="Str. 2", plz="10115", ort="Berlin",
                                      leitweg_id="04011000-12345-34")
        self.zb = Zahlungsbedingung.objects.create(bezeichnung="14 Tage", tage_netto=14, druck_text="Zahlbar in 14 Tagen")
        self.user = get_user_model().objects.create_user("t", password="x" * 14)
        self.client.force_login(self.user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.re = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.k, zahlungsbedingung=self.zb,
                                       rechnungsanschrift="Muster GmbH\nStr. 2\n10115 Berlin", versandkosten=Decimal("5"))
        Position.objects.create(beleg=self.re, bezeichnung="Netzteil", menge=1, einzelpreis=Decimal("60"))
        self.re.berechne()
        self.re.abschliessen()
        self.re.refresh_from_db()

    def kopf(self, **daten):
        felder = {"zahlungsbedingung": self.zb.pk, "versandart": self.re.versandart}
        felder.update(daten)
        return self.client.post(reverse("verkauf:beleg_kopf", args=[self.re.pk]), felder)

    def test_abschluss_merkt_den_zeitpunkt(self):
        self.assertIsNotNone(self.re.abgeschlossen_am)
        self.assertTrue(self.re.gesperrt and self.re.am_abschlusstag and self.re.texte_aenderbar)

    def test_heute_texte_aenderbar_betraege_nicht(self):
        brutto = self.re.summe_brutto
        self.kopf(referenz="4711", referenz_vom="2026-12-01", bezugnahme="Ihre telefonische Bestellung", liefertermin="2026-12-03",
                  vortext="Vor", schlusstext="Danke", bemerkung="intern", versandanschrift="Lager\nWeg 9\n42651 Solingen",
                  rechnungsanschrift="Muster AG\nNeue Str. 3\n10117 Berlin",
                  versandkosten="99", verpackung="9", versicherung="9", rabatt_prozent="50")
        self.re.refresh_from_db()
        self.assertEqual((self.re.referenz, self.re.referenz_vom, self.re.bezugnahme, self.re.liefertermin),
                         ("4711", date(2026, 12, 1), "Ihre telefonische Bestellung", date(2026, 12, 3)))
        self.assertEqual((self.re.vortext, self.re.schlusstext, self.re.bemerkung), ("Vor", "Danke", "intern"))
        self.assertEqual((self.re.kaeufer_name, self.re.kaeufer_strasse), ("Muster AG", "Neue Str. 3"))  # E-Rechnung folgt der Anschrift
        self.assertEqual((self.re.versandkosten, self.re.verpackung, self.re.rabatt_prozent, self.re.summe_brutto),
                         (Decimal("5"), Decimal("0"), Decimal("0"), brutto))

    def test_maske_gibt_die_felder_frei(self):
        html = self.client.get(reverse("verkauf:beleg", args=[self.re.pk])).content.decode()
        self.assertRegex(html, r'name="vortext" rows="5" >')
        self.assertRegex(html, r'name="versandkosten"[^>]*disabled')
        self.assertIn("heute (Abschlusstag)", html)

    def test_am_naechsten_tag_gesperrt(self):
        Beleg.objects.filter(pk=self.re.pk).update(abgeschlossen_am=timezone.now() - timedelta(days=1))  # gestern abgeschlossen
        self.assertFalse(Beleg.objects.get(pk=self.re.pk).am_abschlusstag)
        self.kopf(vortext="zu spät", referenz="X")
        r = self.client.get(reverse("verkauf:beleg", args=[self.re.pk]))
        self.re.refresh_from_db()
        self.assertEqual((self.re.vortext, self.re.referenz), ("", ""))
        self.assertRegex(r.content.decode(), r'name="vortext" rows="5" disabled')

    def test_aeltere_rechnung_ohne_zeitpunkt_gilt_das_belegdatum(self):
        Beleg.objects.filter(pk=self.re.pk).update(abgeschlossen_am=None, belegdatum=timezone.localdate() - timedelta(days=1))
        self.assertFalse(Beleg.objects.get(pk=self.re.pk).am_abschlusstag)
        Beleg.objects.filter(pk=self.re.pk).update(belegdatum=timezone.localdate())
        self.assertTrue(Beleg.objects.get(pk=self.re.pk).am_abschlusstag)

    def test_andere_belegarten_unberuehrt(self):
        g = self.re.gutschrift_erzeugen()
        g.abschliessen()
        g = Beleg.objects.get(pk=g.pk)
        self.assertFalse(g.am_abschlusstag)
        self.assertFalse(g.texte_aenderbar)

    def test_archivierte_e_rechnung_wird_frühere_fassung(self):
        erstes, _ = beleg_pdf_mit_xml(self.re)
        self.kopf(bemerkung="nur intern")  # nicht gedruckt: Archiv bleibt
        self.assertFalse(ERechnungArchivAlt.objects.exists())
        self.kopf(bemerkung="nur intern", schlusstext="Neuer Schlusstext")
        alt = ERechnungArchivAlt.objects.get(beleg=self.re)
        self.assertEqual(bytes(alt.pdf), erstes)
        self.assertIn("schlusstext", alt.grund)
        self.assertEqual(alt.ersetzt_von, self.user)
        self.assertFalse(ERechnungArchiv.objects.filter(beleg=self.re).exists())
        neues, _ = beleg_pdf_mit_xml(Beleg.objects.get(pk=self.re.pk))
        self.assertNotEqual(neues, erstes)
        self.assertTrue(ERechnungArchiv.objects.filter(beleg=self.re).exists())
        with self.assertRaisesMessage(ValueError, "nicht löschen"):
            alt.delete()
        with self.assertRaisesMessage(ValueError, "nicht ändern"):
            alt.save()
