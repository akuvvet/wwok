"""Verwaltung: jeder Abschnitt eines Formulars wird ein Reiter (templates/admin/_reiter.html)."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Mandant


@override_settings(SECURE_SSL_REDIRECT=False)
class VerwaltungReiterTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.client.force_login(get_user_model().objects.create_superuser("chef", "c@example.test", "x" * 14))

    def test_formular_hat_reiterskript_und_alle_abschnitte(self):
        html = self.client.get(reverse("admin:kern_mandant_change", args=[self.m.pk])).content.decode()
        self.assertIn("<script data-wwok-reiter>", html)
        self.assertIn("<style data-wwok-reiter>", html)
        # ohne JavaScript bleiben alle Abschnitte im Formular stehen; das Skript macht aus jedem einen Reiter
        for titel in ("Firma", "Aussehen", "Steuer und Bank", "E-Mail-Versand", "Verlauf"):
            self.assertRegex(html, r'<h2[^>]*class="fieldset-heading"[^>]*>\s*' + titel)

    def test_reiter_brechen_in_die_naechste_reihe_um(self):
        html = self.client.get(reverse("admin:kern_mandant_add")).content.decode()
        stil = html.split("<style data-wwok-reiter>")[1].split("</style>")[0]
        self.assertIn("flex-wrap:wrap", stil)
        self.assertIn("row-gap:0", stil)  # zweite Reihe direkt darunter

    def test_startseite_hat_je_bereich_einen_abschnitt_fuer_die_reiter(self):
        html = self.client.get(reverse("admin:index")).content.decode()
        self.assertIn("<script data-wwok-reiter>", html)
        self.assertIn("window.wwokBereichsreiter", html)
        self.assertGreater(html.count('<caption>'), 1)  # Bereiche stehen ohne JavaScript untereinander
        self.assertIn("wwokBereichsreiter.suchmodus(!!q)", html)  # Suche zeigt Treffer aus allen Bereichen

    def test_listen_bekommen_keine_reiter(self):
        html = self.client.get(reverse("admin:kern_mandant_changelist")).content.decode()
        self.assertIn("classList.contains('change-form')", html)
        self.assertNotIn('id="wwok-menusuche"', html)
