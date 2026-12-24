"""ESD-Keys gehen nach dem Rechnungsabschluss automatisch raus – genau einmal und nur, wenn alles eindeutig ist."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.lager.models import Bewegungsart
from apps.lager.services import buche_manuell
from apps.stammdaten.models import Artikel, Kunde, Steuersatz, Zahlungsbedingung
from apps.verkauf.mail import MailFehler
from apps.verkauf.models import Beleg, Belegart, MailVersand, Position

from . import services, versand


@override_settings(SECURE_SSL_REDIRECT=False, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ESDMailTest(TestCase):
    def setUp(self):
        patch = mock.patch("apps.verkauf.mail.verbindung", return_value=None)
        self.verbindung = patch.start()
        self.addCleanup(patch.stop)
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", absender_email="info@okay.test")
        self.kunde = Kunde.objects.create(nummer="1", name1="Kunde Eins", email="eins@example.test")
        self.zb = Zahlungsbedingung.objects.create(bezeichnung="14 Tage", tage_netto=14)
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.win = Artikel.objects.create(nummer="WIN11", bezeichnung="Windows 11 Pro", steuersatz=st, vk1=Decimal("120"), esd_key=True)
        buche_manuell(self.m, self.win, Bewegungsart.WARENEINGANG, Decimal("20"))
        services.importieren(self.m, self.win, "KEY-A\nKEY-B\nKEY-C")

    def beleg(self, art=Belegart.RECHNUNG, menge="2", **werte):
        werte.setdefault("zahlungsbedingung", self.zb)
        werte.setdefault("kunde", self.kunde)
        b = Beleg.objects.create(mandant=self.m, art=art, **werte)
        Position.objects.create(beleg=b, artikel=self.win, bezeichnung="Windows 11 Pro", menge=Decimal(menge), einzelpreis=Decimal("120"))
        return b

    def abschliessen(self, beleg, **werte):
        with self.captureOnCommitCallbacks(execute=True):
            beleg.abschliessen(**werte)
        return beleg

    def test_genau_einmal_nach_dem_commit(self):
        b = self.beleg()
        with self.captureOnCommitCallbacks() as spaeter:
            b.abschliessen()
        self.assertEqual(len(mail.outbox), 0)  # erst nach dem Commit
        for aufruf in spaeter:
            aufruf()
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, ["eins@example.test"])
        self.assertIn("KEY-A", mail.outbox[0].body)
        self.assertIn("KEY-B", mail.outbox[0].body)
        self.assertEqual((MailVersand.objects.get().bezug, b.esd_mail[0]), ("ESD-Keys", "success"))
        versand.automatisch_senden(b)
        self.abschliessen(b)
        self.assertEqual(len(mail.outbox), 1)

    def test_rechnung_aus_lieferschein(self):
        ls = self.abschliessen(self.beleg(art=Belegart.LIEFERSCHEIN))
        self.assertEqual(len(mail.outbox), 0)  # erst die Rechnung
        re = self.abschliessen(ls.folgebeleg_erzeugen())
        self.assertEqual(len(mail.outbox), 1)
        self.assertIn("KEY-A", mail.outbox[0].body)
        self.assertEqual(MailVersand.objects.get().beleg_id, re.pk)

    def test_nicht_bei_unvollstaendigen_keys(self):
        b = self.abschliessen(self.beleg(menge="4"), esd_ohne_key=True)
        self.assertEqual(len(mail.outbox), 0)
        self.assertEqual(b.esd_mail[0], "warning")
        self.assertIn("nicht vollständig", b.esd_mail[1])

    def test_nicht_ohne_adresse(self):
        b = self.abschliessen(self.beleg(kunde=Kunde.objects.create(nummer="2", name1="Ohne")))
        self.assertEqual(len(mail.outbox), 0)
        self.assertIn("keine E-Mail-Adresse", b.esd_mail[1])

    def test_vorkasse_erst_nach_zahlung(self):
        vorkasse = Zahlungsbedingung.objects.create(bezeichnung="Voraus", vorkasse=True)
        for zb in (vorkasse, None):  # ohne Zahlungsbedingung im Zweifel nicht
            b = self.abschliessen(self.beleg(menge="1", zahlungsbedingung=zb))
            self.assertIn("noch nicht bezahlt", b.esd_mail[1])
        self.assertEqual(len(mail.outbox), 0)

    def test_keys_im_pdf_bei_vorkasse_erst_nach_zahlung(self):
        """Entscheidung des Inhabers 24.12.2026."""
        import io
        from datetime import date

        from pypdf import PdfReader

        from apps.finanzen.models import Zahlart
        from apps.finanzen.services import zahlung_buchen
        from apps.verkauf.pdf import beleg_pdf

        def text(beleg):
            return " ".join(" ".join(s.extract_text() or "" for s in PdfReader(io.BytesIO(beleg_pdf(beleg))).pages).split())

        vorkasse = Zahlungsbedingung.objects.create(bezeichnung="Voraus", vorkasse=True)
        b = self.abschliessen(self.beleg(menge="1", zahlungsbedingung=vorkasse))
        self.assertTrue(versand.keys_im_pdf_zurueckhalten(b))
        unbezahlt = text(b)
        self.assertNotIn("KEY-", unbezahlt)
        self.assertIn("folgen nach Zahlungseingang", unbezahlt)
        zahlung_buchen(b, b.summe_brutto, date.today(), list(Zahlart)[0])
        self.assertFalse(versand.keys_im_pdf_zurueckhalten(b))
        bezahlt = text(b)
        self.assertIn("KEY-", bezahlt)
        self.assertNotIn("folgen nach Zahlungseingang", bezahlt)
        normal = self.abschliessen(self.beleg(menge="1"))  # Zahlungsziel 14 Tage: Keys wie bisher sofort im PDF
        self.assertIn("KEY-", text(normal))
        ohne = self.abschliessen(self.beleg(menge="1", zahlungsbedingung=None))  # ohne Zahlungsbedingung wie bisher
        self.assertFalse(versand.keys_im_pdf_zurueckhalten(ohne))

    def test_keys_im_lieferschein_bei_vorkasse_erst_nach_zahlung(self):
        """Entscheidung des Inhabers 24.12.2026: die Regel gilt auch für den Lieferschein."""
        import io
        from datetime import date

        from pypdf import PdfReader

        from apps.finanzen.models import Zahlart
        from apps.finanzen.services import zahlung_buchen
        from apps.verkauf.pdf import beleg_pdf

        def text(beleg):
            return " ".join(" ".join(s.extract_text() or "" for s in PdfReader(io.BytesIO(beleg_pdf(beleg))).pages).split())

        vorkasse = Zahlungsbedingung.objects.create(bezeichnung="Voraus", vorkasse=True)
        ls = self.abschliessen(self.beleg(art=Belegart.LIEFERSCHEIN, menge="1", zahlungsbedingung=vorkasse))
        self.assertNotIn("KEY-", text(ls))  # noch keine Rechnung
        self.assertIn("folgen nach Zahlungseingang", text(ls))
        re = self.abschliessen(ls.folgebeleg_erzeugen())
        self.assertNotIn("KEY-", text(ls))  # Rechnung offen
        zahlung_buchen(re, re.summe_brutto, date.today(), list(Zahlart)[0])
        self.assertIn("KEY-", text(ls))
        normal = self.abschliessen(self.beleg(art=Belegart.LIEFERSCHEIN, menge="1"))  # Zahlungsziel: wie bisher
        self.assertIn("KEY-", text(normal))

    def test_abgeschaltet_und_ohne_esd_artikel(self):
        Mandant.objects.filter(pk=self.m.pk).update(esd_mail_automatisch=False)
        self.m.refresh_from_db()
        self.abschliessen(self.beleg())
        self.assertEqual(len(mail.outbox), 0)

    def test_mailfehler_verhindert_den_abschluss_nicht(self):
        self.verbindung.side_effect = MailFehler("kein Server")
        b = self.abschliessen(self.beleg())
        b.refresh_from_db()
        self.assertTrue(b.abgeschlossen and b.nummer)
        self.assertFalse(MailVersand.objects.get().erfolgreich)

    def test_unerwarteter_fehler_verhindert_den_abschluss_nicht(self):
        with mock.patch("apps.esd.versand.mail_fuer", side_effect=RuntimeError("kaputt")), self.assertLogs("apps.esd.versand"):
            b = self.abschliessen(self.beleg())
        self.assertTrue(Beleg.objects.get(pk=b.pk).abgeschlossen)
        self.assertEqual(b.esd_mail[0], "error")

    def test_meldung_fuer_die_maske(self):
        b = self.abschliessen(self.beleg())
        with mock.patch("apps.esd.versand.messages") as meldungen:
            versand.meldung_zeigen("anfrage", b)
        meldungen.success.assert_called_once_with("anfrage", b.esd_mail[1])

    def test_abschluss_ueber_die_maske_und_handknopf(self):
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        b = self.beleg()
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("verkauf:beleg_abschliessen", args=[b.pk]))
        self.assertEqual(len(mail.outbox), 1)
        self.client.post(reverse("esd:mail", args=[b.pk]), {"an": "x@example.test", "betreff": "B", "text": "T"})
        self.assertEqual(len(mail.outbox), 2)  # der Handknopf bleibt
