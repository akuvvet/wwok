"""Offene Bestellpositionen (Wunsch des Nutzers 25.12.2026): alle noch nicht gelieferten Positionen aller Bestellungen."""
from datetime import timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Lieferant, Steuersatz

from .models import BestellPosition, BestellStatus, Bestellung


class OffeneBestellpositionenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.fremd = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.td = Lieferant.objects.create(nummer="L1", name1="Techdata GmbH", kurzname="TD")
        self.ing = Lieferant.objects.create(nummer="L2", name1="Ingram Micro", kurzname="IM")
        st = Steuersatz.objects.get(nummer=1)
        self.maus = Artikel.objects.create(nummer="MAUS-4711", bezeichnung="Funkmaus", steuersatz=st)
        self.tast = Artikel.objects.create(nummer="TAST-1", bezeichnung="Tastatur", steuersatz=st)
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.url = reverse("einkauf:bestellpositionen_offen")

    def _pos(self, artikel, menge, geliefert="0", ek="10.00", status=BestellStatus.BESTELLT, lieferant=None, mandant=None,
             nummer="BE-1", **kopf):
        b = Bestellung.objects.create(mandant=mandant or self.m, lieferant=lieferant or self.td, nummer=nummer, status=status, **kopf)
        return BestellPosition.objects.create(bestellung=b, artikel=artikel, bezeichnung=artikel.bezeichnung, menge=D(menge),
                                              geliefert=D(geliefert), ek=D(ek), bestellnummer="LF-" + artikel.nummer)

    def test_nur_offene_positionen_des_mandanten(self):
        offen = self._pos(self.maus, "5", "2", nummer="BE-1", status=BestellStatus.TEIL)
        self._pos(self.tast, "3", "3", nummer="BE-2", status=BestellStatus.TEIL)  # komplett geliefert
        self._pos(self.tast, "4", nummer="BE-3", status=BestellStatus.GELIEFERT)  # Rest geschlossen
        self._pos(self.tast, "4", nummer="BE-4", status=BestellStatus.STORNIERT)
        self._pos(self.tast, "4", nummer="BE-5", status=BestellStatus.ENTWURF)
        self._pos(self.tast, "4", nummer="BE-6", mandant=self.fremd)
        antwort = self.client.get(self.url)
        self.assertEqual([p.pk for p in antwort.context["positionen"]], [offen.pk])
        self.assertEqual(antwort.context["positionen"][0].rest, D("3"))
        self.assertEqual(antwort.context["summe"], D("30.00"))  # 3 offen × 10,00
        self.assertContains(antwort, "BE-1")
        self.assertNotContains(antwort, "BE-6")
        # nicht abgeschlossene nur auf Wunsch
        antwort = self.client.get(self.url, {"entwuerfe": "1"})
        self.assertEqual(antwort.context["anzahl"], 2)
        self.assertContains(antwort, "nicht abgeschlossen")

    def test_filter_lieferant_suche_ueberfaellig_kunde(self):
        heute = timezone.localdate()
        alt = self._pos(self.maus, "2", nummer="BE-1", liefertermin=heute - timedelta(days=3))
        neu = self._pos(self.tast, "1", nummer="BE-2", lieferant=self.ing, liefertermin=heute + timedelta(days=3))
        ids = lambda **p: [x.pk for x in self.client.get(self.url, p).context["positionen"]]
        self.assertEqual(ids(lieferant=str(self.ing.pk)), [neu.pk])
        self.assertEqual(ids(q="maus"), [alt.pk])
        self.assertEqual(ids(q="LF-TAST"), [neu.pk])  # Bestellnr. des Lieferanten
        self.assertEqual(ids(q="BE-2"), [neu.pk])  # Bestellnummer
        self.assertEqual(ids(ueberfaellig="1"), [alt.pk])
        self.assertEqual(ids(kunde="1"), [])
        self.assertEqual(ids(sort="termin"), [alt.pk, neu.pk])
        self.assertContains(self.client.get(self.url), "Liefertermin überschritten")

    def test_csv_export(self):
        self._pos(self.maus, "5", "2", ek="4.50", nummer="BE-1", status=BestellStatus.TEIL)
        antwort = self.client.get(self.url, {"export": "csv"})
        self.assertEqual(antwort["Content-Type"], "text/csv; charset=utf-8")
        inhalt = antwort.content.decode("utf-8-sig")
        self.assertIn("Bestellung;Bestelldatum;Lieferant", inhalt)
        self.assertIn("BE-1;", inhalt)
        self.assertIn(";5;2;3;4,50;13,50;", inhalt)

    def test_knopf_auf_bestellungen(self):
        antwort = self.client.get(reverse("einkauf:bestellungen"))
        self.assertContains(antwort, self.url)
        self.assertContains(self.client.get(self.url), "Keine offenen Bestellpositionen")
