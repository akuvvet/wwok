"""Angebote nachfassen: Liste, Versand auf Klick (höchstens 15), nur einmal, „nicht nachfassen“, Mandantentrennung."""
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde

from . import nachfassen
from .mail import MailFehler, vorlagen_anlegen
from .models import Beleg, Belegart, Mailart, MailVersand, Mailvorlage, Position


@override_settings(SECURE_SSL_REDIRECT=False, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class NachfassenTest(TestCase):
    def setUp(self):
        patch = mock.patch("apps.verkauf.mail.verbindung", return_value=None)
        self.verbindung = patch.start()
        self.addCleanup(patch.stop)
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", absender_email="info@okay.test")
        self.kunde = Kunde.objects.create(nummer="1", name1="Mit Mail GmbH", email="a@example.test")
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def angebot(self, alter=10, kunde=None, mandant=None, **werte):
        b = Beleg.objects.create(mandant=mandant or self.m, art=Belegart.ANGEBOT, kunde=kunde or self.kunde, **werte)
        Position.objects.create(beleg=b, bezeichnung="Dienst", einzelpreis=Decimal("100"))
        b.abschliessen()
        Beleg.objects.filter(pk=b.pk).update(abgeschlossen_am=timezone.now() - timedelta(days=alter))
        b.refresh_from_db()
        return b

    def liste(self):
        return [z["beleg"].pk for z in nachfassen.kandidaten(self.m)]

    def senden(self, *belege):
        return self.client.post(reverse("verkauf:nachfassen_senden"), {"auswahl": [b.pk for b in belege]}, follow=True)

    def test_liste(self):
        ja = self.angebot()
        self.angebot(alter=3)  # zu jung
        self.angebot(gueltig_bis=timezone.localdate() - timedelta(days=1))  # abgelaufen
        umgewandelt = self.angebot()
        umgewandelt.folgebeleg_erzeugen()  # dasselbe Dokument ist jetzt eine Bestellung
        kopiert = self.angebot()
        kopiert.kopieren_als(Belegart.AUFTRAG)
        self.angebot(mandant=Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel"))
        offen = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=self.kunde)  # nicht abgeschlossen
        self.assertEqual(self.liste(), [ja.pk])
        self.assertNotIn(offen.pk, self.liste())
        seite = self.client.get(reverse("verkauf:nachfassen"))
        self.assertContains(seite, ja.nummer)
        self.assertEqual(len(mail.outbox), 0)  # nichts geht von selbst raus

    def test_versanddatum_zaehlt(self):
        b = self.angebot(alter=30)
        MailVersand.objects.create(beleg=b, mandant=self.m, an="a@example.test", betreff="x", text="y", erfolgreich=True,
                                   zeitpunkt=timezone.now() - timedelta(days=2))
        self.assertEqual(self.liste(), [])

    def test_senden_mit_pdf_und_nur_einmal(self):
        b = self.angebot()
        self.senden(b)
        self.senden(b)
        self.assertEqual(len(mail.outbox), 1)
        nachricht = mail.outbox[0]
        self.assertIn(b.nummer, nachricht.subject)
        self.assertEqual(nachricht.to, ["a@example.test"])
        self.assertEqual(nachricht.attachments[0][0], f"{b.nummer}.pdf")
        self.assertEqual(MailVersand.objects.get().bezug, nachfassen.BEZUG)
        self.assertEqual(self.liste(), [])
        self.assertFalse(nachfassen.nachfassen({"beleg": b, "an": "a@example.test"}))

    def test_mailfehler_bleibt_in_der_liste(self):
        b = self.angebot()
        self.verbindung.side_effect = MailFehler("kein Server")
        antwort = self.senden(b)
        self.assertContains(antwort, "kein Server")
        self.assertFalse(MailVersand.objects.get().erfolgreich)
        self.assertEqual(self.liste(), [b.pk])

    def test_ohne_adresse_und_hoechstens_15(self):
        ohne = self.angebot(kunde=Kunde.objects.create(nummer="2", name1="Ohne Mail"))
        belege = [self.angebot() for _ in range(16)]
        antwort = self.senden(ohne, *belege)
        self.assertEqual(len(mail.outbox), 15)
        self.assertContains(antwort, "1 Angebot(e) bleiben in der Liste")
        self.assertEqual(len(self.liste()), 2)

    def test_zeitlimit_laesst_den_rest_offen(self):
        b = self.angebot()
        with mock.patch("apps.kern.zeitlimit.MAIL_ZEITLIMIT", 0):
            self.assertContains(self.senden(b), "Noch offen – bitte erneut senden.")
        self.assertEqual((len(mail.outbox), self.liste()), (0, [b.pk]))

    def test_nicht_nachfassen_sperrt_das_loeschen_nicht(self):
        b = self.angebot()
        self.client.post(reverse("verkauf:nicht_nachfassen", args=[b.pk]))
        self.assertEqual(self.liste(), [])
        self.assertFalse(b.mails.exists())
        self.assertEqual(len(mail.outbox), 0)

    def test_fremder_mandant_und_falsche_belegart(self):
        fremd = self.angebot(mandant=Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel"))
        self.assertEqual(self.client.post(reverse("verkauf:nicht_nachfassen", args=[fremd.pk])).status_code, 404)
        self.senden(fremd)
        self.assertEqual(len(mail.outbox), 0)
        auftrag = Beleg.objects.create(mandant=self.m, art=Belegart.AUFTRAG, kunde=self.kunde)
        with self.assertRaises(ValueError):
            nachfassen.nicht_nachfassen(auftrag)

    def test_vorlage(self):
        vorlagen_anlegen()
        self.assertTrue(Mailvorlage.objects.filter(mandant=self.m, art=Mailart.NACHFASSEN).exists())
