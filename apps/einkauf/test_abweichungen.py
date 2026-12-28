"""Auswertung Abweichungen Bestellung / Wareneingang / Rechnung (Wunsch des Nutzers 28.12.2026)."""
from datetime import timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Lieferant, Steuersatz

from .models import BestellPosition, BestellStatus, Bestellung, Lieferantenrechnung, Wareneingang, WareneingangPosition


class AbweichungenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.fremd = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.td = Lieferant.objects.create(nummer="L1", name1="Techdata GmbH", kurzname="TD")
        self.im = Lieferant.objects.create(nummer="L2", name1="Ingram Micro", kurzname="IM")
        st = Steuersatz.objects.get(nummer=1)
        self.maus = Artikel.objects.create(nummer="MAUS-4711", bezeichnung="Funkmaus", steuersatz=st)
        self.heute = timezone.localdate()
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.url = reverse("einkauf:abweichungen")

    def _bestellung(self, menge="10", ek="5.00", geliefert="0", mandant=None, lieferant=None, nummer="BE-1", **kopf):
        b = Bestellung.objects.create(mandant=mandant or self.m, lieferant=lieferant or self.td, nummer=nummer,
                                      status=BestellStatus.TEIL, datum=self.heute, **kopf)
        bp = BestellPosition.objects.create(bestellung=b, artikel=self.maus, bezeichnung="Funkmaus", menge=D(menge), ek=D(ek),
                                            geliefert=D(geliefert))
        return b, bp

    def _we(self, bp, menge, ek, mandant=None, nummer="WE-1", gebucht=True):
        we = Wareneingang.objects.create(mandant=mandant or self.m, lieferant=bp.bestellung.lieferant, bestellung=bp.bestellung,
                                         nummer=nummer, datum=self.heute)
        WareneingangPosition.objects.create(wareneingang=we, bestellposition=bp, artikel=self.maus, menge=D(menge), ek=D(ek))
        Wareneingang.objects.filter(pk=we.pk).update(gebucht=gebucht)
        return we

    def test_preisabweichung(self):
        _, bp = self._bestellung(ek="5.00")
        self._we(bp, "4", "5.50")
        _, gleich = self._bestellung(ek="3.00", nummer="BE-2")
        self._we(gleich, "1", "3.0001", nummer="WE-2")  # unter 1 Cent: keine Abweichung
        _, offen = self._bestellung(ek="3.00", nummer="BE-3")
        self._we(offen, "1", "9.00", nummer="WE-3", gebucht=False)  # nicht gebucht: zählt nicht
        _, fremd = self._bestellung(ek="3.00", nummer="BE-9", mandant=self.fremd)
        self._we(fremd, "1", "9.00", nummer="WE-9", mandant=self.fremd)
        antwort = self.client.get(self.url)
        preis = antwort.context["preis"]
        self.assertEqual([p.wareneingang.nummer for p in preis], ["WE-1"])
        self.assertEqual(preis[0].diff_gesamt, D("2.00"))
        self.assertEqual(preis[0].diff_prozent, D("10.0"))
        self.assertEqual(antwort.context["preis_summe"], D("2.00"))
        self.assertContains(antwort, "+10,0 %")

    def test_mengen(self):
        self._bestellung(menge="10", geliefert="12", nummer="BE-1")
        self._bestellung(menge="10", geliefert="10", nummer="BE-2")
        b, _ = self._bestellung(menge="3", geliefert="3", nummer="BE-3", lieferant=self.im,
                                notiz=f"Rest nicht mehr lieferbar ({self.heute:%d.%m.%Y}): 7 × MAUS-4711")
        Bestellung.objects.filter(pk=b.pk).update(status=BestellStatus.GELIEFERT)
        antwort = self.client.get(self.url)
        self.assertEqual([p.bestellung.nummer for p in antwort.context["mehr"]], ["BE-1"])
        self.assertEqual(antwort.context["mehr"][0].mehr, D("2"))
        self.assertEqual(antwort.context["mehr"][0].mehr_wert, D("10.00"))
        self.assertEqual([z["bestellung"].nummer for z in antwort.context["weniger"]], ["BE-3"])
        self.assertContains(antwort, "7 × MAUS-4711")
        # Lieferantenfilter
        antwort = self.client.get(self.url, {"lieferant": self.im.pk})
        self.assertEqual(antwort.context["mehr"], [])
        self.assertEqual(len(antwort.context["weniger"]), 1)
        # Zeitraum ohne die Streichung
        alt = self.heute - timedelta(days=400)
        antwort = self.client.get(self.url, {"von": alt.isoformat(), "bis": (alt + timedelta(days=5)).isoformat()})
        self.assertEqual(antwort.context["weniger"], [])
        self.assertEqual(antwort.context["mehr"], [])

    def test_rechnungsabweichung(self):
        _, bp = self._bestellung(ek="5.00")
        we = self._we(bp, "10", "5.00")  # Wareneingang 50,00 netto
        _, bp2 = self._bestellung(ek="5.00", nummer="BE-2")
        we2 = self._we(bp2, "2", "5.00", nummer="WE-2")
        r = Lieferantenrechnung.objects.create(mandant=self.m, lieferant=self.td, rechnungsnummer="R-1", datum=self.heute,
                                               faellig=self.heute, netto=D("52.00"), steuer=D("9.88"), brutto=D("61.88"))
        r.wareneingaenge.add(we)
        ok = Lieferantenrechnung.objects.create(mandant=self.m, lieferant=self.td, rechnungsnummer="R-2", datum=self.heute,
                                                faellig=self.heute, netto=D("10.00"), steuer=D("1.90"), brutto=D("11.90"))
        ok.wareneingaenge.add(we2)
        antwort = self.client.get(self.url)
        self.assertEqual([x.rechnungsnummer for x in antwort.context["rechnung"]], ["R-1"])
        self.assertEqual(antwort.context["rechnung_summe"], D("2.00"))
        self.assertEqual(antwort.context["rechnung_offen"], 1)
        r.abweichung_bestaetigen("Fracht nachberechnet")
        self.assertEqual(len(self.client.get(self.url).context["rechnung"]), 1)  # bestätigt: weiter sichtbar
        self.assertEqual(self.client.get(self.url, {"nur_offene": "1"}).context["rechnung"], [])

    def test_seite_und_knopf(self):
        self.assertContains(self.client.get(reverse("einkauf:bestellungen")), self.url)
        antwort = self.client.get(self.url)
        self.assertContains(antwort, "Keine Preisabweichungen im Zeitraum.")
        self.assertContains(antwort, "Keine Abweichungen zwischen Rechnung und Wareneingang")
        antwort = self.client.get(self.url, {"von": "2026-12-31", "bis": "2026-01-01"})
        self.assertContains(antwort, "Zeitraum ungültig")
