"""Mehrfachauswahl in „Alle Belege“: gemeinsam drucken, gemeinsam mailen, Export der gefilterten Liste."""
import io
from datetime import timedelta
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail as djangomail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook
from pypdf import PdfReader

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Kunde, Steuersatz

from . import belegauswahl, versandliste, zugferd
from .mail import SAMMELVERSAND_MAX
from .models import Beleg, Belegart, MailVersand, Position


@override_settings(SECURE_SSL_REDIRECT=False, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class Basis(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", absender_email="info@okay.test",
                                        smtp_host="smtp.example")
        self.fremd = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.st = Steuersatz.objects.create(bezeichnung="19", prozent=D("19"))
        self.kunde = Kunde.objects.create(nummer="1000", name1="Muster GmbH", email="kunde@example.test")
        self.ohne_mail = Kunde.objects.create(nummer="1001", name1="Ohne Mail KG")
        self.artikel = Artikel.objects.create(nummer="A1", bezeichnung="Maus", steuersatz=self.st)
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.verbindung = mock.patch("apps.verkauf.mail.verbindung", return_value=None).start()
        self.addCleanup(mock.patch.stopall)
        self.nr = 0

    def beleg(self, art=Belegart.ANGEBOT, kunde=None, mandant=None, position=True, **kopf):
        self.nr += 1
        kopf.setdefault("nummer", f"X{self.nr}")
        b = Beleg.objects.create(mandant=mandant or self.m, art=art, kunde=kunde or self.kunde, **kopf)
        if position:
            Position.objects.create(beleg=b, pos=1, artikel=self.artikel, bezeichnung="Maus", menge=D("1"),
                                    einzelpreis=D("10"), steuer_prozent=D("19"))
        return b


class DruckTest(Basis):
    def drucken(self, *belege, **daten):
        return self.client.post(reverse("verkauf:belege_drucken"), {"auswahl": [b.pk for b in belege], **daten})

    def test_ein_pdf_mit_allen_belegen(self):
        antwort = self.drucken(self.beleg(), self.beleg())
        self.assertEqual(antwort["Content-Type"], "application/pdf")
        seiten = PdfReader(io.BytesIO(antwort.content)).pages
        self.assertEqual(len(seiten), 2)
        self.assertIn("X1", seiten[0].extract_text())
        self.assertIn("X2", seiten[1].extract_text())

    def test_gesperrte_werden_gemeldet_und_erst_auf_wunsch_ausgelassen(self):
        gut = self.beleg()
        vorlaeufig = self.beleg(vorlaeufig=True, nummer=None)
        knapp = self.beleg(Belegart.LIEFERSCHEIN)  # nicht abgeschlossen, kein Lagerbestand
        antwort = self.drucken(gut, vorlaeufig, knapp)
        self.assertEqual(antwort["Content-Type"].split(";")[0], "text/html")
        self.assertContains(antwort, "2 Beleg(e) lassen sich nicht drucken")
        self.assertContains(antwort, "Die übrigen 1 drucken")
        self.assertContains(antwort, "Lagerbestand reicht nicht")
        antwort = self.drucken(gut, trotzdem="1")
        self.assertEqual(len(PdfReader(io.BytesIO(antwort.content)).pages), 1)

    def test_vorlaeufige_gehen_auch_mit_trotzdem_nicht_nach_draussen(self):
        antwort = self.drucken(self.beleg(vorlaeufig=True, nummer=None), trotzdem="1")
        self.assertContains(antwort, "kein PDF erzeugt")

    def test_abgeschlossene_rechnung_kommt_aus_dem_archiv_wie_einzeln(self):
        rechnung = self.beleg(Belegart.RECHNUNG)
        Beleg.objects.filter(pk=rechnung.pk).update(abgeschlossen=True)
        with mock.patch("apps.verkauf.zugferd.beleg_pdf_mit_xml", wraps=zugferd.beleg_pdf_mit_xml) as pdf:
            self.drucken(rechnung)
        self.assertEqual(pdf.call_count, 1)

    def test_fremder_mandant_und_leere_auswahl(self):
        fremd = self.beleg(mandant=self.fremd)
        for antwort in (self.drucken(fremd), self.drucken()):
            self.assertRedirects(antwort, reverse("verkauf:belege"), fetch_redirect_response=False)

    def test_nur_per_post(self):
        self.assertEqual(self.client.get(reverse("verkauf:belege_drucken")).status_code, 405)


class MailTest(Basis):
    def mailen(self, *belege):
        antwort = self.client.post(reverse("verkauf:belege_mailen"), {"auswahl": [b.pk for b in belege]})
        self.assertRedirects(antwort, reverse("verkauf:belege_mail_ergebnis"), fetch_redirect_response=False)
        return self.client.get(antwort["Location"])

    def test_jeder_beleg_als_eigene_mail_mit_pdf(self):
        antwort = self.mailen(self.beleg(), self.beleg())
        self.assertEqual(len(djangomail.outbox), 2)
        self.assertEqual(djangomail.outbox[0].to, ["kunde@example.test"])
        self.assertEqual(djangomail.outbox[0].attachments[0][0], "X1.pdf")
        self.assertEqual(MailVersand.objects.filter(erfolgreich=True).count(), 2)
        self.assertContains(antwort, "2 Mail(s) gesendet")
        self.client.get(reverse("verkauf:belege_mail_ergebnis"))  # Neuladen sendet nicht noch einmal
        self.assertEqual(len(djangomail.outbox), 2)

    def test_ohne_adresse_vorlaeufig_ohne_position_und_ohne_bestand_uebersprungen(self):
        antwort = self.mailen(self.beleg(kunde=self.ohne_mail), self.beleg(vorlaeufig=True, nummer=None),
                              self.beleg(position=False), self.beleg(Belegart.LIEFERSCHEIN))
        self.assertEqual(djangomail.outbox, [])
        for grund in ("Keine E-Mail-Adresse", "nicht gespeichert", "ohne Position", "Lagerbestand reicht nicht"):
            self.assertContains(antwort, grund)
        self.assertContains(antwort, "4 nicht gesendet")

    def test_hoechstens_15_je_lauf_und_rest_nachsenden(self):
        belege = [self.beleg() for _ in range(SAMMELVERSAND_MAX + 2)]
        antwort = self.mailen(*belege)
        self.assertEqual(len(djangomail.outbox), SAMMELVERSAND_MAX)
        self.assertContains(antwort, "Rest senden (2)")
        self.assertEqual(antwort.context["rest"], [b.pk for b in belege[-2:]])

    def test_fehler_beim_senden_bricht_den_lauf_nicht_ab(self):
        from .mail import MailFehler
        self.verbindung.side_effect = [MailFehler("Server weg"), None]
        antwort = self.mailen(self.beleg(), self.beleg())
        self.assertContains(antwort, "Server weg")
        self.assertContains(antwort, "1 Mail(s) gesendet")


class MailAbschnittTest(MailTest):
    def test_eben_gesendet_wird_uebersprungen_und_spaeter_wieder_erlaubt(self):
        b = self.beleg()
        self.mailen(b)
        antwort = self.mailen(b)  # zweiter Tab bzw. erneutes Absenden
        self.assertContains(antwort, "Eben schon gesendet")
        self.assertEqual(len(djangomail.outbox), 1)
        MailVersand.objects.update(zeitpunkt=timezone.now() - timedelta(minutes=11))
        self.mailen(b)
        self.assertEqual(len(djangomail.outbox), 2)

    def test_zeitlimit_setzt_sich_ueber_die_ergebnisseite_fort(self):
        belege = [self.beleg(), self.beleg()]
        with mock.patch.object(belegauswahl, "ABSCHNITT", 0):
            antwort = self.mailen(*belege)
            self.assertContains(antwort, "Noch 1 offen")
            self.assertEqual(len(djangomail.outbox), 1)
            antwort = self.client.post(reverse("verkauf:belege_mailen_weiter"), follow=True)
        self.assertContains(antwort, "2 Mail(s) gesendet")
        self.assertNotContains(antwort, "Noch 1 offen")
        self.assertEqual(len(djangomail.outbox), 2)

    def test_stand_ist_vor_dem_senden_gesichert(self):
        belege = [self.beleg(), self.beleg()]
        gesichert = []
        stand = belegauswahl.mail_beginnen(belege)
        belegauswahl.mail_fortsetzen(self.m, stand, None, lambda: gesichert.append((len(stand["offen"]), len(djangomail.outbox))))
        self.assertEqual(gesichert, [(1, 0), (1, 1), (0, 1), (0, 2)])


class ExportTest(Basis):
    def test_csv_enthaelt_die_gefilterte_liste_ueber_alle_seiten(self):
        for _ in range(55):
            self.beleg()
        self.beleg(Belegart.AUFTRAG, nummer="AB-anders")
        self.beleg(mandant=self.fremd, nummer="FREMD")
        antwort = self.client.get(reverse("verkauf:belege_export", args=["csv"]), {"art": "AN", "status": "", "von": ""})
        text = antwort.content.decode("utf-8-sig")
        self.assertEqual(len(text.strip().splitlines()), 56)  # Kopf + 55
        self.assertNotIn("AB-anders", text)
        self.assertNotIn("FREMD", text)

    def test_excel_mit_zahlen_und_ohne_formeln(self):
        self.beleg(referenz="=1+1")
        antwort = self.client.get(reverse("verkauf:belege_export", args=["xlsx"]))  # ohne Filter: Vorauswahl der Liste
        blatt = load_workbook(io.BytesIO(antwort.content)).active
        self.assertEqual([z.value for z in blatt[1]], belegauswahl.KOPF)
        self.assertEqual(blatt["F2"].data_type, "s")
        self.assertIsInstance(blatt["I2"].value, (int, float))

    def test_unbekanntes_format(self):
        self.assertEqual(self.client.get("/verkauf/belege/export/pdf/").status_code, 404)


class ListeTest(Basis):
    def test_haken_sammelknoepfe_und_exportlinks(self):
        b = self.beleg()
        html = self.client.get(reverse("verkauf:belege"), {"art": "AN"}).content.decode()
        self.assertIn(f'name="auswahl" value="{b.pk}"', html)
        self.assertIn("data-alle", html)
        self.assertIn("0 ausgewählt", html)
        self.assertIn(reverse("verkauf:belege_export", args=["xlsx"]) + "?art=AN", html)


class VersandRegelTest(Basis):
    def test_abfrage_entspricht_den_packpositionen(self):
        leistung = Artikel.objects.create(nummer="L1", bezeichnung="Einbau", typ="L", steuersatz=self.st)
        lizenz = Artikel.objects.create(nummer="E1", bezeichnung="Key", steuersatz=self.st, esd_key=True)

        def schein(*positionen):
            b = self.beleg(Belegart.LIEFERSCHEIN, position=False)
            for i, (artikel, menge) in enumerate(positionen, 1):
                Position.objects.create(beleg=b, pos=i, artikel=artikel, typ=artikel.typ, bezeichnung="x", menge=D(menge),
                                        einzelpreis=D("1"))
            Beleg.objects.filter(pk=b.pk).update(abgeschlossen=True)
            return b
        erwartet = schein((self.artikel, "1"), (leistung, "1"))
        schein((leistung, "1"))
        schein((lizenz, "1"))
        schein((self.artikel, "0"))
        alle = list(Beleg.objects.filter(art=Belegart.LIEFERSCHEIN))
        self.assertEqual(versandliste.zu_versenden(self.m), [erwartet])
        self.assertEqual([b for b in alle if versandliste.packpositionen(b)], [erwartet])
