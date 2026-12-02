"""Wunsch des Nutzers 02.12.2026: Preislisten über die Oberfläche sofort abrufen (Knopf „Jetzt abrufen“), ohne SSH."""
import io
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.kern.models import Mandant
from apps.stammdaten.models import Lieferant

from . import preislisten
from .models import Preislistenprofil


@override_settings(SECURE_SSL_REDIRECT=False)
class JetztAbrufenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        lf = Lieferant.objects.create(nummer="L1", name1="KOSATEC")
        self.ftp = Preislistenprofil.objects.create(lieferant=lf, name="Kosatec", quelle="ftp", adresse="ftp.example.de",
                                                    sp_bestellnummer="1", sp_ek="2")
        self.upload = Preislistenprofil.objects.create(lieferant=lf, name="Hand", quelle="upload", sp_bestellnummer="1", sp_ek="2")

    def anmelden(self, admin=True):
        benutzer = get_user_model().objects.create_user("u", password="x" * 14, is_staff=admin)
        self.client.force_login(benutzer)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def test_knopf_nur_fuer_abrufbare_profile(self):
        self.anmelden()
        seite = self.client.get(reverse("einkauf:preislisten")).content.decode()
        self.assertEqual(seite.count('name="profil" value='), 1)
        self.assertIn(f'name="profil" value="{self.ftp.pk}"', seite)
        self.assertIn("Alle jetzt abrufen", seite)

    def test_einzeln_und_alle_starten_im_hintergrund(self):
        self.anmelden()
        with mock.patch("apps.einkauf.preislisten.abruf_starten") as start:
            r = self.client.post(reverse("einkauf:preislisten"), {"aktion": "abrufen", "profil": self.ftp.pk}, follow=True)
            self.assertContains(r, "Abruf gestartet: Kosatec")
            start.assert_called_once_with([self.ftp.pk])
            self.client.post(reverse("einkauf:preislisten"), {"aktion": "abrufen"})
            start.assert_called_with(None)
            self.client.post(reverse("einkauf:preislisten"), {"aktion": "abrufen", "profil": self.upload.pk})
            self.assertEqual(start.call_count, 2)  # Upload-Profile haben keinen Abruf

    def test_laufender_import_und_mitarbeiter_gesperrt(self):
        Preislistenprofil.objects.filter(pk=self.ftp.pk).update(laeuft_seit=timezone.now())
        self.anmelden()
        with mock.patch("apps.einkauf.preislisten.abruf_starten") as start:
            r = self.client.post(reverse("einkauf:preislisten"), {"aktion": "abrufen", "profil": self.ftp.pk}, follow=True)
            self.assertContains(r, "läuft bereits ein Import")
            self.client.logout()
            self.anmelden_mitarbeiter()
            self.client.post(reverse("einkauf:preislisten"), {"aktion": "abrufen", "profil": self.ftp.pk})
        start.assert_not_called()

    def anmelden_mitarbeiter(self):
        benutzer = get_user_model().objects.create_user("m", password="x" * 14)
        self.client.force_login(benutzer)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def test_befehl_mit_profil(self):
        zweites = Preislistenprofil.objects.create(lieferant=self.ftp.lieferant, name="Zweit", quelle="url", adresse="https://x.de",
                                                   sp_bestellnummer="1", sp_ek="2")
        with mock.patch("apps.einkauf.preislisten.abrufen", side_effect=RuntimeError("kein Netz")) as abruf:
            call_command("preislisten_abrufen", "--profil", str(zweites.pk), stdout=io.StringIO(), stderr=io.StringIO())
        self.assertEqual([c.args[0].pk for c in abruf.call_args_list], [zweites.pk])

    def test_abruf_starten_ruft_befehl_auf(self):
        with mock.patch("subprocess.Popen") as popen:
            preislisten.abruf_starten([7])
        befehl = popen.call_args.args[0]
        self.assertEqual(befehl[-3:], ["preislisten_abrufen", "--profil", "7"])
        self.assertIn("gestartet", preislisten.abruf_protokoll())
