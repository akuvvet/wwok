import xml.etree.ElementTree as ET
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde
from apps.verkauf.models import Beleg, Belegart, Position

from .models import Lastschrift

NS = {"p": "urn:iso:std:iso:20022:tech:xsd:pain.008.001.02"}


@override_settings(SECURE_SSL_REDIRECT=False)
class LastschriftTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", iban="DE02120300000000202051",
                                        glaeubiger_id="DE98ZZZ09999999999")
        self.k = Kunde.objects.create(nummer="1", name1="Muster GmbH", iban="DE89370400440532013000", lastschrift=True,
                                      sepa_mandatsreferenz="M-1", sepa_mandat_datum=date(2026, 1, 5))
        self.ohne = Kunde.objects.create(nummer="2", name1="Ohne Mandat", lastschrift=True)
        self.re = self.rechnung(self.k)
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14, is_staff=True))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.morgen = (date.today() + timedelta(days=1)).isoformat()

    def rechnung(self, kunde):
        b = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=kunde)
        Position.objects.create(beleg=b, bezeichnung="Dienst", einzelpreis=Decimal("100"))
        b.abschliessen()
        b.refresh_from_db()
        return b

    def export(self, belege, einzug=None):
        return self.client.post(reverse("finanzen:lastschrift_export"),
                                {"auswahl": [b.pk for b in belege], "einzug": einzug or self.morgen})

    def test_liste_zeigt_faelligkeit_und_faellige_rot(self):
        from apps.stammdaten.models import Zahlungsbedingung
        spaeter = self.rechnung(self.k)
        zb = Zahlungsbedingung.objects.create(bezeichnung="14 Tage", tage_netto=14)
        Beleg.objects.filter(pk=spaeter.pk).update(zahlungsbedingung=zb)
        r = self.client.get(reverse("finanzen:lastschrift"))
        self.assertContains(r, "<th>Fällig</th>")
        zeilen = {z["beleg"].pk: z for z in r.context["zeilen"]}
        self.assertTrue(zeilen[self.re.pk]["ist_faellig"])         # ohne Zahlungsziel: ab Rechnungsdatum fällig
        self.assertFalse(zeilen[spaeter.pk]["ist_faellig"])        # 14 Tage Ziel: noch nicht fällig
        self.assertContains(r, (spaeter.belegdatum + timedelta(days=14)).strftime("%d.%m.%Y"))
        self.assertContains(r, 'class="faellig"', count=1)

    def test_nur_kunden_mit_haken_lastschrift(self):
        """Wunsch des Nutzers 10.12.2026: ohne Haken „Lastschrift“ (Kunde → Steuer & Bank) kein Einzug, auch mit Mandat."""
        kein = Kunde.objects.create(nummer="3", name1="Zahlt selbst", iban="DE89370400440532013000",
                                    sepa_mandatsreferenz="M-3", sepa_mandat_datum=date(2026, 1, 5))
        re_kein = self.rechnung(kein)
        r = self.client.get(reverse("finanzen:lastschrift"))
        nummern = [z["beleg"].nummer for z in r.context["zeilen"]]
        self.assertIn(self.re.nummer, nummern)
        self.assertNotIn(re_kein.nummer, nummern)
        r = self.export([re_kein])
        self.assertRedirects(r, reverse("finanzen:lastschrift"), fetch_redirect_response=False)
        self.assertFalse(Lastschrift.objects.exists())
        Kunde.objects.filter(pk=kein.pk).update(lastschrift=True)
        self.assertEqual(self.export([re_kein]).status_code, 200)

    def test_lastschriftkunde_wird_nicht_gemahnt(self):
        """Vorgabe des Nutzers 24.12.2026: weder Mahnvorschlag noch Zahlungserinnerung, Erstellen und Senden gesperrt."""
        from apps.verkauf.mail import MailFehler

        from . import erinnerung, mahnversand, services
        selbst = Kunde.objects.create(nummer="4", name1="Zahlt selbst", email="selbst@example.test")
        andere = self.rechnung(selbst)
        alt = date.today() - timedelta(days=60)
        Beleg.objects.filter(pk__in=[self.re.pk, andere.pk]).update(belegdatum=alt)
        self.assertEqual([z["beleg"].pk for z in services.mahnvorschlag(self.m)], [andere.pk])
        self.assertEqual([z["beleg"].pk for z in erinnerung.kandidaten(self.m)], [andere.pk])
        with self.assertRaisesMessage(ValueError, "Lastschriftkunde"):
            services.mahnung_erstellen(self.re, 1)
        mahnung = services.mahnung_erstellen(andere, 1)  # vor dem Mandat erstellt: geht danach nicht mehr raus
        Kunde.objects.filter(pk=selbst.pk).update(lastschrift=True)
        mahnung.refresh_from_db()
        with self.assertRaisesMessage(MailFehler, "Lastschriftkunde"):
            mahnversand.mahnung_senden(mahnung)
        self.assertIsNone(mahnung.gesendet_am)

    def test_rechnung_ohne_lastschrift_einziehbar_mit_hinweis(self):
        """Vorgabe des Nutzers 24.12.2026: Mandat nach der Rechnung erteilt – Einzug möglich, die Zeile trägt den Hinweis."""
        from apps.stammdaten.models import Zahlungsbedingung
        mit = self.rechnung(self.k)
        ziel = self.rechnung(self.k)
        Beleg.objects.filter(pk=mit.pk).update(
            zahlungsbedingung=Zahlungsbedingung.objects.create(bezeichnung="Bankeinzug", lastschrift=True))
        Beleg.objects.filter(pk=ziel.pk).update(
            zahlungsbedingung=Zahlungsbedingung.objects.create(bezeichnung="14 Tage netto", tage_netto=14))
        r = self.client.get(reverse("finanzen:lastschrift"))
        zeilen = {z["beleg"].pk: z["ohne_lastschrift"] for z in r.context["zeilen"]}
        self.assertEqual((zeilen[mit.pk], zeilen[ziel.pk], zeilen[self.re.pk]), ("", "14 Tage netto", "ohne Zahlungsbedingung"))
        self.assertContains(r, "nicht mit Lastschrift ausgestellt (14 Tage netto)")
        self.assertEqual(self.export([ziel]).status_code, 200)
        self.assertTrue(Lastschrift.objects.filter(beleg=ziel).exists())

    def test_haken_in_der_kundenmaske(self):
        r = self.client.get(reverse("stammdaten:kunde_bearbeiten", args=[self.k.pk]))
        self.assertContains(r, 'name="lastschrift"')

    def test_datei_aufbau_und_protokoll(self):
        r = self.export([self.re])
        self.assertEqual(r.status_code, 200)
        wurzel = ET.fromstring(r.content)
        self.assertEqual(wurzel.find(".//p:PmtInf/p:PmtTpInf/p:SeqTp", NS).text, "FRST")
        self.assertEqual(wurzel.find(".//p:DrctDbtTxInf/p:InstdAmt", NS).text, "119.00")
        self.assertEqual(wurzel.find(".//p:MndtRltdInf/p:MndtId", NS).text, "M-1")
        self.assertEqual(wurzel.find(".//p:CdtrSchmeId//p:Othr/p:Id", NS).text, "DE98ZZZ09999999999")
        self.assertEqual(Lastschrift.objects.get().betrag, Decimal("119.00"))

    def test_zweiter_einzug_ist_folgelastschrift_und_doppelt_gesperrt(self):
        self.export([self.re])
        r = self.export([self.re])  # derselbe Beleg nochmal
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Lastschrift.objects.count(), 1)
        ls = Lastschrift.objects.get()
        self.client.post(reverse("finanzen:lastschrift_aufheben", args=[ls.pk]), {"grund": "Rücklastschrift"})
        self.assertTrue(Lastschrift.objects.get().aufgehoben)
        zweite = self.rechnung(self.k)
        r = self.export([zweite])
        self.assertEqual(ET.fromstring(r.content).find(".//p:SeqTp", NS).text, "FRST")  # aufgehobene zählt nicht

    def test_sepa_datum_steht_in_der_tabelle_und_sperrt_erneutes_erzeugen(self):
        """Wunsch des Nutzers 15.12.2026: Datum der erzeugten Lastschrift in der Tabelle; solange es steht, keine zweite Datei."""
        r = self.client.get(reverse("finanzen:lastschrift"))
        self.assertContains(r, ">SEPA erzeugt</th>")
        self.assertContains(r, f'name="auswahl" value="{self.re.pk}"')
        self.assertNotContains(r, "sepa-zurueck-")
        self.export([self.re])
        ls = Lastschrift.objects.get()
        r = self.client.get(reverse("finanzen:lastschrift"))
        zeile = next(z for z in r.context["zeilen"] if z["beleg"].pk == self.re.pk)
        self.assertEqual(zeile["lastschrift"], ls)
        self.assertNotContains(r, f'name="auswahl" value="{self.re.pk}"')  # nicht mehr anhakbar
        heute = date.today().strftime("%d.%m.%Y")
        self.assertContains(r, f'form="sepa-zurueck-{ls.pk}"')  # Datum ist der Knopf zum Zurücksetzen …
        self.assertContains(r, f"SEPA-Datum {heute} für {self.re.nummer} zurücksetzen?")  # … mit Rückfrage
        r = self.client.post(reverse("finanzen:lastschrift_export"), {"auswahl": [self.re.pk], "einzug": self.morgen}, follow=True)
        self.assertContains(r, "schon eine Lastschriftdatei erzeugt")
        self.assertEqual(Lastschrift.objects.count(), 1)

    def test_sepa_datum_zuruecksetzen_erlaubt_erneutes_erzeugen(self):
        self.export([self.re])
        ls = Lastschrift.objects.get()
        seite = self.client.get(reverse("finanzen:lastschrift")).content.decode()
        formular = seite.split(f'id="sepa-zurueck-{ls.pk}"')[1].split("</form>")[0]
        self.assertIn(reverse("finanzen:lastschrift_aufheben", args=[ls.pk]), formular)
        self.assertIn('name="grund" value="SEPA-Datum zurückgesetzt', formular)
        self.client.post(reverse("finanzen:lastschrift_aufheben", args=[ls.pk]),
                         {"grund": "SEPA-Datum zurückgesetzt – Lastschrift wird neu erzeugt"})
        ls.refresh_from_db()
        self.assertTrue(ls.aufgehoben)
        r = self.client.get(reverse("finanzen:lastschrift"))
        self.assertContains(r, f'name="auswahl" value="{self.re.pk}"')  # wieder anhakbar, Datum ist weg
        self.assertNotContains(r, "sepa-zurueck-")
        self.assertEqual(self.export([self.re]).status_code, 200)
        self.assertEqual(Lastschrift.objects.filter(aufgehoben=False).count(), 1)

    def test_sepa_datum_ohne_adminrecht_nur_anzeige(self):
        self.export([self.re])
        ls = Lastschrift.objects.get()
        self.client.force_login(get_user_model().objects.create_user("mitarbeiter", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        r = self.client.get(reverse("finanzen:lastschrift"))
        self.assertContains(r, date.today().strftime("%d.%m.%Y"))
        self.assertNotContains(r, "sepa-zurueck-")
        self.client.post(reverse("finanzen:lastschrift_aufheben", args=[ls.pk]), {"grund": "x"})
        self.assertFalse(Lastschrift.objects.get().aufgehoben)

    def test_aufheben_ohne_grund_wird_abgelehnt(self):
        self.export([self.re])
        ls = Lastschrift.objects.get()
        self.client.post(reverse("finanzen:lastschrift_aufheben", args=[ls.pk]), {"grund": "  "})
        self.assertFalse(Lastschrift.objects.get().aufgehoben)

    def test_ignorierter_bankumsatz_wieder_oeffnen(self):
        from .models import Bankumsatz
        u = Bankumsatz.objects.create(mandant=self.m, buchungsdatum=date.today(), betrag=Decimal("5"), name="X",
                                      zweck="Z", pruefsumme="abc")
        url = reverse("finanzen:bank_zuordnen", args=[u.pk])
        self.client.post(url, {"aktion": "ignorieren"})
        u.refresh_from_db()
        self.assertEqual(u.status, "ignoriert")
        self.client.post(url, {"aktion": "oeffnen"})
        u.refresh_from_db()
        self.assertEqual(u.status, "offen")

    def test_mandat_fehlt_blockiert(self):
        re2 = self.rechnung(self.ohne)
        r = self.export([re2], einzug=self.morgen)
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Lastschrift.objects.count(), 0)
        self.assertContains(self.client.get(reverse("finanzen:lastschrift")), "fehlt: IBAN, Mandatsreferenz, Mandatsdatum")

    def test_einzugsdatum_nicht_heute(self):
        r = self.export([self.re], einzug=date.today().isoformat())
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Lastschrift.objects.count(), 0)
