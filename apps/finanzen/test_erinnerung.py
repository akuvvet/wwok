"""Zahlungserinnerung vor der ersten Mahnung, Mahnlauf „erstellen und senden“, Export und Auswahl der Offenen Posten."""
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from openpyxl import load_workbook

from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde, Zahlungsbedingung
from apps.verkauf.models import Beleg, Belegart, Mailart, MailVersand, Mailvorlage, Position

from . import erinnerung, services
from .models import Mahnung, Zahlart


@override_settings(SECURE_SSL_REDIRECT=False, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class Basis(TestCase):
    def setUp(self):
        patch = mock.patch("apps.verkauf.mail.verbindung", return_value=None)
        self.verbindung = patch.start()
        self.addCleanup(patch.stop)
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", absender_email="rechnung@okay.test")
        self.zb = Zahlungsbedingung.objects.create(bezeichnung="10 Tage", tage_netto=10, tage_mahnung=11)
        self.mit = self.kunde("Mit Mail GmbH", "a@example.test")
        self.ohne = self.kunde("Ohne Mail GmbH")
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def kunde(self, name, email=""):
        return Kunde.objects.create(nummer=str(Kunde.objects.count() + 1), name1=name, email=email)

    def rechnung(self, kunde, faellig_seit=5, mandant=None):
        b = Beleg.objects.create(mandant=mandant or self.m, art=Belegart.RECHNUNG, kunde=kunde, zahlungsbedingung=self.zb)
        Position.objects.create(beleg=b, bezeichnung="Dienst", einzelpreis=Decimal("100"))
        b.abschliessen()
        Beleg.objects.filter(pk=b.pk).update(belegdatum=date.today() - timedelta(days=faellig_seit + 10))  # fällig nach 10 Tagen netto
        b.refresh_from_db()
        return b

    def nummern(self):
        return [z["beleg"].nummer for z in erinnerung.kandidaten(self.m)]


class ErinnerungTest(Basis):
    def senden(self, *belege, **daten):
        return self.client.post(reverse("finanzen:mahnwesen_erinnern"), {"auswahl": [b.pk for b in belege], **daten}, follow=True)

    def test_liste_nur_faellige_ungemahnte_offene_des_mandanten(self):
        ja = self.rechnung(self.mit, 3)
        self.rechnung(self.mit, 2)  # noch keine 3 Tage
        services.mahnung_erstellen(self.rechnung(self.mit, 30), 1)  # schon gemahnt
        bezahlt = self.rechnung(self.mit, 30)
        services.zahlung_buchen(bezahlt, bezahlt.summe_brutto, date.today(), Zahlart.choices[0][0])
        zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.rechnung(self.mit, 30, zone)
        self.assertEqual(self.nummern(), [ja.nummer])
        seite = self.client.get(reverse("finanzen:mahnwesen"))
        self.assertContains(seite, "Freundliche Zahlungserinnerung")
        self.assertContains(seite, f'name="auswahl" value="{ja.pk}" aria-label="{ja.nummer} erinnern" checked')
        self.assertEqual(len(mail.outbox), 0)  # nichts geht von selbst raus

    def test_senden_mit_pdf_und_nur_einmal(self):
        b = self.rechnung(self.mit)
        services.zahlung_buchen(b, Decimal("19.00"), date.today(), Zahlart.choices[0][0])
        r = self.senden(b)
        self.assertContains(r, "1 Zahlungserinnerung(en) per E-Mail gesendet.")
        nachricht = mail.outbox[0]
        self.assertEqual(nachricht.to, ["a@example.test"])
        self.assertIn(f"Zahlungserinnerung zu Rechnung {b.nummer}", nachricht.subject)
        self.assertIn("100,00 €", nachricht.body)  # offener Rest, nicht der Rechnungsbetrag
        self.assertEqual((nachricht.attachments[0][0], nachricht.attachments[0][2]), (f"{b.nummer}.pdf", "application/pdf"))
        protokoll = MailVersand.objects.get()
        self.assertEqual((protokoll.beleg_id, protokoll.bezug, protokoll.erfolgreich), (b.pk, erinnerung.BEZUG, True))
        self.assertEqual(self.nummern(), [])
        self.assertContains(self.senden(b), "übersprungen")
        self.assertEqual(len(mail.outbox), 1)

    def test_doppelter_aufruf_mit_alter_liste_sendet_nicht_erneut(self):
        self.rechnung(self.mit)
        zeile = erinnerung.kandidaten(self.m)[0]
        self.assertTrue(erinnerung.erinnern(zeile))
        self.assertFalse(erinnerung.erinnern(zeile))
        self.assertEqual(len(mail.outbox), 1)

    def test_fehler_wird_protokolliert_und_rechnung_bleibt_in_der_liste(self):
        b = self.rechnung(self.mit)
        self.verbindung.side_effect = OSError("Server nicht erreichbar")
        r = self.senden(b)
        self.assertContains(r, "Versand fehlgeschlagen")
        self.assertFalse(MailVersand.objects.get().erfolgreich)
        self.assertEqual(self.nummern(), [b.nummer])

    def test_ohne_adresse_und_leere_auswahl(self):
        b = self.rechnung(self.ohne)
        self.assertContains(self.senden(b), "Ohne E-Mail-Adresse, nicht gesendet")
        self.assertContains(self.senden(), "Keine Rechnung ausgewählt.")
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(self.client.get(reverse("finanzen:mahnwesen_erinnern")).status_code, 405)

    def test_fremder_mandant_wird_nicht_erinnert(self):
        zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.senden(self.rechnung(self.mit, 30, zone))
        self.assertEqual(len(mail.outbox), 0)

    def test_hoechstens_15_je_lauf(self):
        belege = [self.rechnung(self.kunde(f"K{i}", f"k{i}@example.test")) for i in range(16)]
        r = self.senden(*belege)
        self.assertEqual(len(mail.outbox), 15)
        self.assertContains(r, "1 Erinnerung(en) sind noch offen")
        self.assertEqual(len(self.nummern()), 1)

    def test_zeitlimit_laesst_den_rest_offen(self):
        b = self.rechnung(self.mit)
        with mock.patch("apps.kern.zeitlimit.MAIL_ZEITLIMIT", 0):
            self.assertContains(self.senden(b), "Noch offen – bitte erneut senden.")
        self.assertEqual((len(mail.outbox), self.nummern()), (0, [b.nummer]))

    def test_eigene_vorlage_und_zurueck_zu_den_offenen_posten(self):
        Mailvorlage.objects.create(mandant=self.m, art=Mailart.ZAHLUNGSERINNERUNG, betreff="Offen {nummer}", text="{offen}")
        b = self.rechnung(self.mit)
        ziel = reverse("finanzen:offene_posten") + "?nur=ueberfaellig"
        r = self.senden(b, zurueck=ziel)
        self.assertEqual(r.redirect_chain[-1][0], ziel)
        self.assertEqual(mail.outbox[0].subject, f"Offen {b.nummer}")
        self.assertEqual(self.senden(b, zurueck="https://fremd.example/").redirect_chain[-1][0], reverse("finanzen:mahnwesen"))


class ErstellenUndSendenTest(Basis):
    def lauf(self, *belege, **daten):
        return self.client.post(reverse("finanzen:mahnungen_erstellen"),
                                {"auswahl": [f"{b.pk}:1" for b in belege], "aktion": "senden", **daten}, follow=True)

    def test_sendet_mit_adresse_und_merkt_den_rest_zum_druck_vor(self):
        a, b = self.rechnung(self.mit, 30), self.rechnung(self.ohne, 30)
        r = self.lauf(a, b)
        self.assertContains(r, "2 Mahnung(en) erstellt.")
        self.assertContains(r, "1 Mahnung(en) per E-Mail gesendet.")
        self.assertContains(r, "Ohne E-Mail-Adresse, nicht gesendet")
        self.assertEqual([n.to for n in mail.outbox], [["a@example.test"]])
        offen = Mahnung.objects.get(beleg=b)
        self.assertEqual(r.redirect_chain[-1][0], f"{reverse('finanzen:mahnwesen')}?nur=offen&wahl={offen.pk}")
        self.assertContains(r, f'value="{offen.pk}" aria-label="{offen} auswählen" checked')

    def test_hoechstens_15_mails(self):
        r = self.lauf(*[self.rechnung(self.kunde(f"K{i}", f"k{i}@example.test"), 30) for i in range(16)])
        self.assertEqual(Mahnung.objects.count(), 16)
        self.assertEqual(len(mail.outbox), 15)
        self.assertContains(r, "1 Mahnung(en) sind noch nicht gesendet")

    def test_ohne_senden_bleibt_der_zweistufige_weg(self):
        r = self.client.post(reverse("finanzen:mahnungen_erstellen"), {"auswahl": [f"{self.rechnung(self.mit, 30).pk}:1"]}, follow=True)
        self.assertContains(r, "unten drucken oder per E-Mail senden")
        self.assertEqual(len(mail.outbox), 0)

    def test_falsche_stufe_sendet_nichts(self):
        b = self.rechnung(self.mit, 30)
        r = self.client.post(reverse("finanzen:mahnungen_erstellen"), {"auswahl": [f"{b.pk}:2"], "aktion": "senden"}, follow=True)
        self.assertContains(r, "Mahnstufe 1 dran")
        self.assertEqual((Mahnung.objects.count(), len(mail.outbox)), (0, 0))


class OffenePostenTest(Basis):
    url = reverse("finanzen:offene_posten")

    def test_csv_und_excel_mit_filter(self):
        a, b = self.rechnung(self.mit), self.rechnung(self.ohne)
        r = self.client.get(self.url, {"ausgabe": "csv", "q": "mit mail"})
        self.assertIn("attachment", r["Content-Disposition"])
        text = r.content.decode("utf-8-sig")
        self.assertIn(a.nummer, text)
        self.assertIn(";119,00;", text)
        self.assertNotIn(b.nummer, text)
        r = self.client.get(self.url, {"ausgabe": "xlsx"})
        zeilen = list(load_workbook(BytesIO(r.content)).active.values)
        self.assertEqual(len(zeilen), 3)
        self.assertEqual(zeilen[1][8], 119)

    def test_export_nur_eigener_mandant_und_formel_bleibt_text(self):
        zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.rechnung(self.mit, 5, zone)
        self.rechnung(self.kunde("=1+1"))
        blatt = load_workbook(BytesIO(self.client.get(self.url, {"ausgabe": "xlsx"}).content)).active
        self.assertEqual((blatt["D2"].value, blatt["D2"].data_type), ("=1+1", "s"))
        text = self.client.get(self.url, {"ausgabe": "csv"}).content.decode("utf-8-sig")
        self.assertEqual(len(text.splitlines()), 2)  # Kopf und nur die eigene Rechnung (Nummern zählen je Mandant)

    def test_csv_ohne_formeln(self):
        self.rechnung(self.kunde('=HYPERLINK("x")'))
        text = self.client.get(self.url, {"ausgabe": "csv"}).content.decode("utf-8-sig")
        self.assertIn("'=HYPERLINK", text)
        self.assertIn(";119,00;", text)

    def test_auswahl_und_knopf_je_zeile(self):
        a, b = self.rechnung(self.mit), self.rechnung(self.ohne, 30)
        m = services.mahnung_erstellen(b, 1)
        seite = self.client.get(self.url)
        self.assertContains(seite, f'value="{a.pk}" data-offen="119.00"')
        self.assertContains(seite, reverse("verkauf:beleg_mail", args=[a.pk]))
        self.assertContains(seite, reverse("finanzen:mahnung_mail", args=[m.pk]))
        self.assertNotContains(seite, reverse("verkauf:beleg_mail", args=[b.pk]))
        self.assertContains(seite, "ausgabe=xlsx")
