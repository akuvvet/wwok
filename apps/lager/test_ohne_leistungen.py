"""Leistungen (Typ L) erscheinen weder in „Artikel & Bestand“ noch in Inventur und Zählliste (Wunsch des Nutzers 04.12.2026)."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Steuersatz

from .models import Bewegungsart
from .services import buche_manuell


@override_settings(SECURE_SSL_REDIRECT=False)
class OhneLeistungenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.ware = Artikel.objects.create(nummer="1000", bezeichnung="Maus Funk", steuersatz=st)
        Artikel.objects.create(nummer="1001", bezeichnung="Maus PS2", typ="G", steuersatz=st)
        Artikel.objects.create(nummer="9000", bezeichnung="Maus einrichten", typ="L", steuersatz=st)
        buche_manuell(self.m, self.ware, Bewegungsart.WARENEINGANG, Decimal("2"))
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def test_artikel_und_bestand_ohne_leistungen(self):
        for filter_ in ({}, {"q": "maus"}, {"sort": "vk"}):
            r = self.client.get(reverse("lager:uebersicht"), filter_)
            self.assertEqual(sorted(z["artikel"].nummer for z in r.context["zeilen"]), ["1000", "1001"], filter_)
        r = self.client.get(reverse("lager:uebersicht"), {"ausgabe": "csv"})
        self.assertNotIn("Maus einrichten", r.content.decode("utf-8-sig"))

    def test_inventur_und_zaehlliste_ohne_leistungen(self):
        r = self.client.get(reverse("lager:inventur_liste"), {"q": "maus"})
        self.assertNotIn("9000", [z["artikel"].nummer for z in r.context["zeilen"]])
        r = self.client.get(reverse("lager:inventur_liste"), {"q": "maus", "ausgabe": "csv"})
        self.assertNotIn("Maus einrichten", r.content.decode("utf-8-sig"))
