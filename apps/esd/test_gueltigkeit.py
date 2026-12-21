"""Gültigkeit von ESD-Keys (Auftrag des Nutzers 21.12.2026): nach „gültig bis“ wird ein Key nicht mehr vergeben,
auch wenn er noch frei ist; ohne Datum ist er unbeschränkt gültig."""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.kern.models import Mandant
from apps.lager.models import Bewegungsart
from apps.lager.services import buche_manuell
from apps.stammdaten.models import Artikel, Kunde, Steuersatz
from apps.verkauf.models import Beleg, Belegart, Position

from . import services
from .models import ESDKey


@override_settings(SECURE_SSL_REDIRECT=False)
class GueltigkeitTest(TestCase):
    def setUp(self):
        self.heute = timezone.localdate()
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.k = Kunde.objects.create(nummer="1", name1="Kunde Eins")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.win = Artikel.objects.create(nummer="WIN11", bezeichnung="Windows 11 Pro", steuersatz=st, vk1=Decimal("120"), esd_key=True)
        buche_manuell(self.m, self.win, Bewegungsart.WARENEINGANG, Decimal("50"))
        self.user = get_user_model().objects.create_superuser("t", password="x" * 14)

    def key(self, key, gueltig_bis=None, max_vergaben=1):
        return ESDKey.objects.create(mandant=self.m, artikel=self.win, key=key, gueltig_bis=gueltig_bis, max_vergaben=max_vergaben)

    def verkaufen(self, menge="1"):
        b = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.k)
        Position.objects.create(beleg=b, artikel=self.win, bezeichnung="Windows 11 Pro", menge=Decimal(menge), einzelpreis=Decimal("120"))
        return b

    def test_abgelaufener_key_wird_nicht_vergeben(self):
        alt = self.key("ALT", self.heute - timedelta(days=1), max_vergaben=5)
        gut = self.key("GUT")
        b = self.verkaufen()
        b.abschliessen()
        self.assertEqual(b.esd_vergaben.get().key, gut)
        alt.refresh_from_db()
        self.assertEqual((alt.vergeben, alt.frei, alt.abgelaufen), (0, 0, True))

    def test_nur_abgelaufene_keys_fehlen(self):
        self.key("ALT", self.heute - timedelta(days=1))
        b = self.verkaufen()
        p = b.positionen.get()
        with self.assertRaises(services.KeysFehlen):
            services.zuordnen(p, 1)
        self.assertEqual(services.fehlende_keys(b), [(p, 1)])

    def test_letzter_tag_zaehlt_noch_und_leer_ist_unbeschraenkt(self):
        heute = self.key("HEUTE", self.heute)
        ohne = self.key("OHNE")
        self.assertFalse(heute.abgelaufen)
        self.assertFalse(ohne.abgelaufen)
        b = self.verkaufen("2")
        b.abschliessen()
        self.assertEqual({v.key.key for v in b.esd_vergaben.all()}, {"HEUTE", "OHNE"})

    def test_bestand_zaehlt_abgelaufene_nicht_als_frei(self):
        self.key("ALT", self.heute - timedelta(days=3), max_vergaben=10)
        self.key("GUT", self.heute + timedelta(days=30), max_vergaben=2)
        self.assertEqual(services.bestand(self.m, self.win),
                         {"keys": 2, "frei": 2, "gesperrt": 0, "vergeben": 0, "abgelaufen": 1})

    def test_import_mit_gueltigkeit_und_nachtragen(self):
        bis = date(2027, 12, 31)
        self.assertEqual(services.importieren(self.m, self.win, "K1\nK2", 1, bis), (2, 0))
        self.assertEqual(set(ESDKey.objects.values_list("gueltig_bis", flat=True)), {bis})
        neu = date(2028, 6, 30)
        self.assertEqual(services.importieren(self.m, self.win, "K1", 1, neu), (0, 1))  # vorhandener Key: Datum übernommen
        self.assertEqual(ESDKey.objects.get(key="K1").gueltig_bis, neu)
        services.importieren(self.m, self.win, "K1")  # ohne Datum bleibt die Gültigkeit
        self.assertEqual(ESDKey.objects.get(key="K1").gueltig_bis, neu)

    def test_datum_lesen(self):
        self.assertEqual(services.datum_lesen("31.12.2027"), date(2027, 12, 31))
        self.assertEqual(services.datum_lesen("2027-12-31"), date(2027, 12, 31))
        self.assertIsNone(services.datum_lesen(""))
        with self.assertRaises(ValueError):
            services.datum_lesen("bald")

    def test_csv_fuenfte_spalte(self):
        self.win.esd_key = False
        self.win.save()
        daten = "OKAY;WIN11;A-1;1;31.12.2027\nOKAY;WIN11;A-2;1\nOKAY;WIN11;A-3;1;\n".encode()
        self.assertEqual(services.csv_importieren(daten), (3, 0, 1))
        self.assertEqual(ESDKey.objects.get(key="A-1").gueltig_bis, date(2027, 12, 31))
        self.assertIsNone(ESDKey.objects.get(key="A-2").gueltig_bis)
        self.assertIsNone(ESDKey.objects.get(key="A-3").gueltig_bis)
        with self.assertRaises(services.CsvFehler) as ctx:
            services.csv_importieren("OKAY;WIN11;A-4;1;irgendwann\n".encode())
        self.assertIn("nicht lesbar", ctx.exception.fehler[0])

    def test_masken(self):
        self.client.force_login(self.user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        url = reverse("esd:artikel", args=[self.win.pk])
        self.client.post(url, {"keys": "NEU-1", "max_vergaben": "1", "gueltig_bis": "2027-03-31"})
        self.assertEqual(ESDKey.objects.get(key="NEU-1").gueltig_bis, date(2027, 3, 31))
        self.key("ALT", self.heute - timedelta(days=1))
        r = self.client.get(url)
        self.assertContains(r, "31.03.2027")
        self.assertContains(r, "1 abgelaufen")
        self.assertNotContains(self.client.get(url + "?status=frei"), "<code>ALT</code>")
        abgelaufen = self.client.get(url + "?status=abgelaufen")
        self.assertContains(abgelaufen, "<code>ALT</code>")
        self.assertNotContains(abgelaufen, "<code>NEU-1</code>")
        zeile = next(z for z in self.client.get(reverse("esd:uebersicht")).context["zeilen"] if z["artikel"] == self.win)
        self.assertEqual((zeile["keys"], zeile["frei"], zeile["abgelaufen"]), (2, 1, 1))
        fehler = self.client.post(url, {"keys": "NEU-2", "max_vergaben": "1", "gueltig_bis": "kaputt"}, follow=True)
        self.assertContains(fehler, "nicht lesbar")
        self.assertFalse(ESDKey.objects.filter(key="NEU-2").exists())
