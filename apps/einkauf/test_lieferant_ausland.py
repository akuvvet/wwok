"""Lieferanten im Ausland und Fremdwährung (Wunsch des Nutzers 08.12.2026): Steuerart am Lieferanten (EG-Ausland/Drittland
ohne USt, Netto = Brutto) und Rechnungen/Gutschriften in z. B. USD – Brutto ist der gezahlte Euro-Betrag, der Kurs ergibt sich."""
from datetime import date
from decimal import Decimal
from importlib import import_module

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.forms.models import model_to_dict
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.forms import LieferantForm
from apps.stammdaten.models import Lieferant, Steuerart

from . import services
from .models import Lieferantengutschrift, Lieferantenrechnung


@override_settings(SECURE_SSL_REDIRECT=False)
class LieferantAuslandTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.cn = Lieferant.objects.create(nummer="L9", name1="Shenzhen Software Ltd.", kurzname="Shenzhen", land="CN",
                                           steuerart=Steuerart.DRITTLAND, waehrung="USD")
        self.de = Lieferant.objects.create(nummer="L1", name1="API GmbH", kurzname="API")
        self.client.force_login(get_user_model().objects.create_superuser("t", "t@example.test", "x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def erfassen(self, lieferant, **extra):
        daten = {"lieferant": lieferant.pk, "lieferant_text": lieferant.kurzname, "rechnungsnummer": "R-1",
                 "datum": "2026-12-01", "netto": "", "brutto": "920,00", **extra}
        return self.client.post(reverse("einkauf:rechnung_neu"), daten, follow=True)

    def test_ust_satz(self):
        self.assertEqual(self.de.ust_satz, Decimal("19"))
        self.assertEqual(self.cn.ust_satz, Decimal("0"))

    def test_drittland_ohne_ust_und_kurs(self):
        self.erfassen(self.cn, waehrung="USD", betrag_fremd="1.000,00")
        r = Lieferantenrechnung.objects.get()
        self.assertEqual((r.netto, r.steuer, r.brutto), (Decimal("920.00"), Decimal("0.00"), Decimal("920.00")))
        self.assertEqual((r.waehrung, r.betrag_fremd), ("USD", Decimal("1000.00")))
        self.assertEqual(r.kurs, Decimal("1.0870"))  # 1000 / 920
        seite = self.client.get(reverse("einkauf:rechnung", args=[r.pk]))
        self.assertContains(seite, "1.000,00 USD")
        self.assertContains(seite, "Kurs 1 € = 1,0870 USD")
        liste = self.client.get(reverse("einkauf:rechnungen"))
        self.assertContains(liste, "1.000,00 USD")

    def test_inland_weiter_mit_19_prozent(self):
        self.erfassen(self.de)
        r = Lieferantenrechnung.objects.get()
        self.assertEqual((r.netto, r.steuer, r.waehrung, r.betrag_fremd), (Decimal("773.11"), Decimal("146.89"), "EUR", None))
        self.assertIsNone(r.kurs)

    def test_fremdwaehrung_ohne_betrag_wird_abgelehnt(self):
        r = self.erfassen(self.cn, waehrung="USD", betrag_fremd="")
        self.assertFalse(Lieferantenrechnung.objects.exists())
        self.assertContains(r, "Betrag der Rechnung in USD")
        self.assertEqual(self.client.session.get("rechnung_entwurf") or {}, {})  # Entwurf wurde schon angezeigt

    def test_eur_ignoriert_fremdbetrag_und_unbekannte_waehrung(self):
        self.assertEqual(services.fremdwaehrung_pruefen("EUR", Decimal("5")), ("EUR", None))
        with self.assertRaises(ValueError):
            services.fremdwaehrung_pruefen("XYZ", Decimal("5"))
        with self.assertRaises(ValueError):
            services.fremdwaehrung_pruefen("USD", Decimal("-1"))

    def test_maske_zeigt_vorgaben_des_lieferanten(self):
        seite = self.client.get(reverse("einkauf:rechnungen"))
        self.assertContains(seite, 'data-steuerart="3" data-waehrung="USD"')
        self.assertContains(seite, 'name="betrag_fremd"')
        self.assertContains(seite, 'name="waehrung"')

    def test_gutschrift_in_usd(self):
        r = self.client.post(reverse("einkauf:gutschrift_neu"), {
            "lieferant": self.cn.pk, "nummer": "G-1", "datum": "2026-12-01", "netto": "46", "steuer": "0", "brutto": "46",
            "waehrung": "USD", "betrag_fremd": "50"}, follow=True)
        g = Lieferantengutschrift.objects.get()
        self.assertEqual((g.waehrung, g.betrag_fremd, g.steuer), ("USD", Decimal("50.00"), Decimal("0.00")))
        self.assertContains(r, "50,00 USD")
        self.assertIn("50.00 USD", g.historie)

    def test_lieferantenmaske_hat_steuerart_und_waehrung(self):
        daten = {k: ("" if v is None else v) for k, v in model_to_dict(self.de).items()}
        daten.update(steuerart="", waehrung="")
        form = LieferantForm(daten, instance=self.de)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual((form.cleaned_data["steuerart"], form.cleaned_data["waehrung"]), (Steuerart.INLAND, "EUR"))
        self.assertIn("steuerart", dict((k, f) for k, _, f in LieferantForm.TABS)["bank"])

    def test_migration_belegt_steuerart_aus_land(self):
        modul = import_module("apps.stammdaten.migrations.0041_lieferant_steuerart_waehrung")
        fr = Lieferant.objects.create(nummer="L2", name1="Paris SARL", land="FR")
        us = Lieferant.objects.create(nummer="L3", name1="NY Inc.", land="us")
        modul.steuerart_aus_land(django_apps, None)
        for l in (fr, us, self.de):
            l.refresh_from_db()
        self.assertEqual((fr.steuerart, us.steuerart, self.de.steuerart), (2, 3, 1))
