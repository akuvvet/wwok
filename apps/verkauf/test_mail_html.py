"""Gestaltete Mails (Wunsch des Nutzers 15.12.2026): Unterschrift des Benutzers, Logo des Mandanten und Firmenfuß."""
import shutil
import tempfile
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail as djangomail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.middleware import _lokal
from apps.kern.models import Mandant
from apps.kern.test_logo import png
from apps.stammdaten.models import Anrede, Ansprechpartner, Kunde

from .mail import PFLICHT, ausfuellen, senden_an, vorlage_fehler, vorschlag
from .mail_html import benutzername, kontakt_email, mail_html
from .models import Beleg, Belegart, Mailart, Mailvorlage

MEDIEN = tempfile.mkdtemp()


@override_settings(SECURE_SSL_REDIRECT=False, MEDIA_ROOT=MEDIEN, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class MailHtmlTest(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIEN, ignore_errors=True)

    def setUp(self):
        self.m = Mandant.objects.create(
            kurzname="ZONE", firmenname="ZONE Testhandel", strasse="Musterstr. 9", plz="12345", ort="Musterstadt",
            telefon="+49 000 111", email="info@zone.example", absender_email="info@zone.example", smtp_host="smtp.example",
            internet="www.zone.example", inhaber="Erika Muster", ust_id="DE000000000", steuernummer="1/2/3", eori="DE0000",
            bankname="Testbank", iban="DE02120300000000202051", datenschutz_url="https://www.zone.example/datenschutz", farbe="#83bb2a")
        self.benutzer = get_user_model().objects.create_user("ak", password="x" * 14, first_name="Anton", last_name="Kunze",
                                                             email="a.kunze@zone.example")
        self.kunde = Kunde.objects.create(nummer="1", name1="Kunde GmbH", email="k@example.test")
        self.addCleanup(lambda: setattr(_lokal, "benutzer", None))

    def test_unterschrift_ist_der_benutzer(self):
        self.assertEqual(benutzername(self.benutzer), "A. Kunze")
        self.assertEqual(benutzername(get_user_model().objects.create_user("nurname", password="x" * 14)), "")  # kein Anmeldename als Unterschrift
        self.assertEqual(benutzername(None), "")
        _lokal.benutzer = self.benutzer
        b = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.kunde, nummer="RE2026-00001")
        self.assertTrue(vorschlag(b)[2].endswith("Mit freundlichen Grüßen\nA. Kunze"))

    def test_ohne_benutzer_unterschreibt_die_firma(self):
        _lokal.benutzer = None
        self.assertTrue(ausfuellen(self.m, Mailart.LIEFERANT, {"anrede": "Hallo", "nummer": "B1", "firma": "F"})[1]
                        .endswith("Mit freundlichen Grüßen\nZONE Testhandel"))

    def test_anrede_nennt_den_gewaehlten_ansprechpartner(self):
        ap = Ansprechpartner.objects.create(kunde=self.kunde, nachname="Beispiel", anrede=Anrede.objects.get_or_create(bezeichnung="Frau", defaults={"nummer": 902})[0])
        b = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.kunde, nummer="RE2026-00002", ansprechpartner=ap)
        self.assertTrue(vorschlag(b)[2].startswith("Sehr geehrte Frau Beispiel,"))

    def test_platzhalter_benutzer_ist_in_jeder_vorlage_erlaubt(self):
        for art in Mailart:
            self.assertEqual(vorlage_fehler(art, "Betreff", "".join("{%s} " % n for n in PFLICHT.get(art, ())) + "Text {benutzer}"), "", art)

    def test_visitenkarte(self):
        html = mail_html(self.m, "Hallo <b>, siehe https://example.test/x\n\nMit freundlichen Grüßen\nA. Kunze\n\nPS: Nachsatz", self.benutzer)
        self.assertIn('<a href="https://example.test/x"', html)
        self.assertIn("PS: Nachsatz", html)  # nur die Namenszeile wandert in die Karte
        self.assertEqual(html.count("A. Kunze"), 1)  # der Name steht nur in der Karte, nicht doppelt
        self.assertIn("Hallo &lt;b&gt;,", html)
        for wert in ('href="tel:+49000111"', 'href="mailto:a.kunze@zone.example"', 'href="https://www.zone.example"', "border-left:5px solid #83bb2a",
                     "Inhaber Erika Muster", "USt-ID DE000000000", "EORI DE0000", "Testbank DE02 1203 0000 0000 2020 51",
                     'href="https://www.zone.example/datenschutz"', 'src="cid:logo"'):
            self.assertIn(wert, html)
        Mandant.objects.filter(pk=self.m.pk).update(telefon="", internet="", inhaber="", datenschutz_url="")
        self.m.refresh_from_db()
        html = mail_html(self.m, "Hallo", None, "")
        for wort in ("tel:", "Inhaber", "Datenschutzinformation", "<img"):
            self.assertNotIn(wort, html)
        self.assertIn("ZONE Testhandel", html)

    def test_eigene_adresse_nur_in_der_domain_des_mandanten(self):
        self.assertEqual(kontakt_email(self.m, self.benutzer), "a.kunze@zone.example")
        self.benutzer.email = "a.kunze@andere.example"
        self.assertEqual(kontakt_email(self.m, self.benutzer), "info@zone.example")
        self.assertEqual(kontakt_email(self.m, None), "info@zone.example")

    def test_versand_enthaelt_text_html_logo_und_pdf_zuerst(self):
        self.m.logo.save("logo.png", SimpleUploadedFile("logo.png", png()))
        with mock.patch("apps.verkauf.mail.verbindung", return_value=None):
            senden_an(self.m, "k@example.test", "Betreff", "Hallo\n\nMit freundlichen Grüßen\nA. Kunze", pdf=b"%PDF-1.4 test",
                      dateiname="RE1.pdf", benutzer=self.benutzer)
        nachricht = djangomail.outbox[-1]
        self.assertEqual(nachricht.body, "Hallo\n\nMit freundlichen Grüßen\nA. Kunze")  # reine Textfassung bleibt
        html, art = nachricht.alternatives[0]
        self.assertEqual(art, "text/html")
        self.assertIn('src="cid:logo"', html)
        self.assertEqual(nachricht.attachments[0][0], "RE1.pdf")  # der Beleg bleibt der erste Anhang
        roh = nachricht.message().as_string()
        self.assertIn("Content-ID: <logo>", roh)
        self.assertIn("Content-Disposition: inline", roh)

    def test_versand_ohne_logo_hat_kein_bild(self):
        with mock.patch("apps.verkauf.mail.verbindung", return_value=None):
            senden_an(self.m, "k@example.test", "Betreff", "Hallo", benutzer=self.benutzer)
        nachricht = djangomail.outbox[-1]
        self.assertNotIn("<img", nachricht.alternatives[0][0])
        self.assertEqual(nachricht.attachments, [])

    def test_vorschau_in_der_verwaltung(self):
        self.m.logo.save("logo.png", SimpleUploadedFile("logo.png", png()))
        chef = get_user_model().objects.create_superuser("chef", password="x" * 14, first_name="Clara", last_name="Chef")
        self.client.force_login(chef)
        seite = self.client.get(reverse("admin:kern_mandant_change", args=[self.m.pk]))
        self.assertContains(seite, reverse("admin:kern_mandant_mailvorschau", args=[self.m.pk]))
        for feld in ("internet", "inhaber", "eori", "bankname", "datenschutz_url"):
            self.assertContains(seite, f'name="{feld}"')
        r = self.client.get(reverse("admin:kern_mandant_mailvorschau", args=[self.m.pk]))
        self.assertContains(r, "C. Chef")
        self.assertContains(r, 'src="data:image/png;base64,')
        self.assertContains(r, "ZONE Testhandel")
        self.assertContains(r, "border-radius:999px")  # Kontaktknöpfe der Visitenkarte
        self.client.logout()
        self.assertEqual(self.client.get(reverse("admin:kern_mandant_mailvorschau", args=[self.m.pk])).status_code, 302)


class MailvorlageMigrationTest(TestCase):
    def test_nur_die_standard_schlussformel_wird_umgestellt(self):
        import importlib

        from django.apps import apps as registry
        migration = importlib.import_module("apps.verkauf.migrations.0053_mailvorlage_unterschrift_benutzer")
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        standard = Mailvorlage.objects.create(mandant=m, art=Mailart.RECHNUNG, betreff="B", text="Hallo\r\n\r\nMit freundlichen Grüßen\r\n{firma}\r\n")
        eigen = Mailvorlage.objects.create(mandant=m, art=Mailart.ANGEBOT, betreff="B", text="Hallo\n\nViele Grüße\n{firma}")
        mahnung = Mailvorlage.objects.create(mandant=m, art=Mailart.MAHNUNG, betreff="B", text="X\n\nMit freundlichen Grüßen\n{firma}")
        migration.unterschrift_benutzer(registry, None)
        for v in (standard, eigen, mahnung):
            v.refresh_from_db()
        self.assertEqual(standard.text, "Hallo\n\nMit freundlichen Grüßen\n{benutzer}")
        self.assertEqual(eigen.text, "Hallo\n\nViele Grüße\n{firma}")
        self.assertTrue(mahnung.text.endswith("{firma}"))


@override_settings(MEDIA_ROOT=MEDIEN)
class LogoInhaberMigrationTest(TestCase):
    def test_fuellt_nur_leere_angaben(self):
        import importlib

        from django.apps import apps as registry
        migration = importlib.import_module("apps.kern.migrations.0016_mandant_logo_inhaber")
        okay = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel", inhaber="Schon Eingetragen")
        zone.logo.save("eigen.png", SimpleUploadedFile("eigen.png", png()))
        andere = Mandant.objects.create(kurzname="DRITTE", firmenname="Dritte Firma")
        migration.einspielen(registry, None)
        for m in (okay, zone, andere):
            m.refresh_from_db()
        self.assertEqual(okay.inhaber, "Oguz Özdemir")
        self.assertTrue(okay.logo.name.endswith(".jpg"))
        with okay.logo.open("rb") as datei:
            self.assertEqual(datei.read(2), b"\xff\xd8")  # JPEG
        self.assertEqual(zone.inhaber, "Schon Eingetragen")  # vorhandene Angaben bleiben
        self.assertIn("eigen", zone.logo.name)
        self.assertEqual((andere.inhaber, bool(andere.logo)), ("", False))
        self.assertTrue((migration.LOGOS / "zone.jpg").exists())
