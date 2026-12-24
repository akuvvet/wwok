"""„Zuletzt geöffnet“ in der Schnellbedienung: merken, Reihenfolge, Mandantentrennung."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.db import DatabaseError
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern import zuletzt
from apps.kern.models import AenderungsProtokoll, Mandant, Zuletzt
from apps.stammdaten.models import Artikel, Kunde, Lieferant, Steuersatz
from apps.verkauf.models import Beleg, Belegart


@override_settings(SECURE_SSL_REDIRECT=False)
class ZuletztTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.m2 = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.user = get_user_model().objects.create_superuser("chef", password="x" * 14)
        self.client.force_login(self.user)
        self.waehle(self.m)
        self.kunde = Kunde.objects.create(nummer="10001", name1="Muster GmbH")
        self.lieferant = Lieferant.objects.create(nummer="70001", name1="Großhandel AG")
        self.artikel = Artikel.objects.create(nummer="A1", bezeichnung="Laptop", steuersatz=Steuersatz.objects.get(nummer=1))
        self.beleg = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=self.kunde, nummer="AN1")

    def waehle(self, mandant):
        s = self.client.session
        s["mandant_id"] = mandant.pk
        s.save()

    def oeffnen(self, ziel, obj):
        url = reverse(ziel, args=[obj.pk])
        self.assertEqual(self.client.get(url).status_code, 200, url)
        return url

    def liste(self):
        return self.client.get(reverse("schnellsuche")).json()["zuletzt"]

    def test_detailseiten_werden_gemerkt_neueste_zuerst_ohne_dubletten(self):
        beleg = self.oeffnen("verkauf:beleg", self.beleg)
        kunde = self.oeffnen("verkauf:kunde", self.kunde)
        lieferant = self.oeffnen("einkauf:lieferant", self.lieferant)
        artikel = self.oeffnen("lager:artikel", self.artikel)
        self.oeffnen("verkauf:beleg", self.beleg)
        self.assertEqual([t["url"] for t in self.liste()], [beleg, artikel, lieferant, kunde])
        self.assertEqual(self.liste()[0]["titel"], "AN1")
        self.assertEqual({t["gruppe"] for t in self.liste()}, {"Zuletzt geöffnet"})
        self.assertFalse(AenderungsProtokoll.objects.filter(tabelle="kern.Zuletzt").exists())

    def test_datenbankfehler_beim_merken_laesst_die_seite_stehen(self):
        with mock.patch.object(zuletzt, "merken", side_effect=DatabaseError("gesperrt")), self.assertLogs("apps.kern.zuletzt"):
            self.oeffnen("verkauf:kunde", self.kunde)

    def test_je_mandant_getrennt_und_fremde_belege_fallen_weg(self):
        self.oeffnen("verkauf:beleg", self.beleg)
        self.waehle(self.m2)
        self.assertEqual(self.liste(), [])
        zuletzt.merken(self.user, self.m2, "beleg", self.beleg.pk)  # Beleg des anderen Mandanten
        self.assertEqual(self.liste(), [])

    def test_fehlerseiten_und_listen_werden_nicht_gemerkt(self):
        self.client.get(reverse("verkauf:beleg", args=[999999]))
        self.client.get(reverse("verkauf:belege"))
        self.assertFalse(Zuletzt.objects.exists())

    def test_hoechstens_zehn_und_anonymisierte_und_geloeschte_fehlen(self):
        kunden = [Kunde.objects.create(nummer=f"2{i:04}", name1=f"K{i}") for i in range(12)]
        for k in kunden:
            zuletzt.merken(self.user, self.m, "kunde", k.pk)
        self.assertEqual(len(self.liste()), zuletzt.ANZAHL)
        Kunde.objects.filter(pk=kunden[-1].pk).update(anonymisiert=True)
        Kunde.objects.filter(pk=kunden[-2].pk).delete()
        self.assertEqual(self.liste()[0]["titel"], f"{kunden[-3].nummer} – K9")

    def test_immer_zwei_abfragen_und_keine_dubletten(self):
        for _ in range(3):  # erstes Anlegen wie jedes spätere Merken
            with self.assertNumQueries(2):
                zuletzt.merken(self.user, self.m, "kunde", self.kunde.pk)
        self.assertEqual(Zuletzt.objects.get().eintraege, [["kunde", self.kunde.pk]])

    def test_suche_mit_text_liefert_keine_zuletzt_liste(self):
        self.assertNotIn("zuletzt", self.client.get(reverse("schnellsuche"), {"q": "Muster"}).json())
