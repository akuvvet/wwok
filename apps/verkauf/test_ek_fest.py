"""EK an der Belegposition festschreiben (Entscheidung des Nutzers 28.12.2026): beim Abschluss von Rechnung und Gutschrift wird der
EK der Belegmaske je Position gespeichert; spätere Preisänderungen ändern Marge, Kalkulation und Rohertrag dieses Belegs nicht.
Gutschriften übernehmen den festen EK der Rechnungsposition. Altbelege ohne festen EK rechnen weiter mit dem aktuellen EK."""
from datetime import date
from decimal import Decimal as D

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.kern import auswertungen
from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Artikeltyp, Kunde, Steuersatz

from .models import Beleg, Belegart, Position, Ruecknahme


@override_settings(SECURE_SSL_REDIRECT=False)
class EkFestTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.k = Kunde.objects.create(nummer="1", name1="Muster GmbH")
        st = Steuersatz.objects.get_or_create(bezeichnung="19", defaults={"prozent": D("19")})[0]
        # Leistung: keine Lagerbuchung und kein Lieferschein nötig, EK = Kosten
        self.einrichtung = Artikel.objects.create(steuersatz=st, nummer="L-EIN", bezeichnung="Einrichtung", typ=Artikeltyp.L,
                                                  kosten=D("20"))
        self.ohne_kosten = Artikel.objects.create(steuersatz=st, nummer="L-0", bezeichnung="Beratung", typ=Artikeltyp.L)

    def rechnung(self, *positionen, abschliessen=True):
        b = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.k)
        for artikel, menge, preis in positionen:
            Position.objects.create(beleg=b, artikel=artikel, typ=artikel.typ if artikel else "A",
                                    bezeichnung=artikel.bezeichnung if artikel else "frei", menge=D(menge), einzelpreis=D(preis))
        b.berechne()
        if abschliessen:
            b.abschliessen()
        b.refresh_from_db()
        return b

    def kosten(self, wert):
        Artikel.objects.filter(pk=self.einrichtung.pk).update(kosten=D(wert))

    def test_abschluss_schreibt_ek_fest_und_preisaenderung_wirkt_nicht_mehr(self):
        re = self.rechnung((self.einrichtung, "2", "50"), (self.ohne_kosten, "1", "30"), (None, "1", "10"))
        ek = {p.bezeichnung: p.ek_fest for p in re.positionen.all()}
        self.assertEqual(ek, {"Einrichtung": D("20"), "Beratung": None, "frei": None})
        vorher = re.kalkulation()
        self.assertEqual(vorher["ek"], D("40.00"))
        self.kosten("35")
        re = Beleg.objects.get(pk=re.pk)
        self.assertEqual(re.kalkulation()["ek"], D("40.00"))
        self.assertEqual(re.kalkulation()["marge_ware"], vorher["marge_ware"])
        self.assertEqual(re.ek_und_marge()[0], D("40.00"))
        self.assertTrue(re.ek_und_marge()[2])  # Beratung ohne Kosten und freie Position: EK unvollständig
        position = re.positionen.get(artikel=self.einrichtung)
        self.assertEqual(position.ek_stueck, D("20"))
        heute = timezone.localdate()
        bericht = auswertungen.rohertrag_kunden(self.m, date(heute.year, 1, 1), heute)
        self.assertEqual(bericht["summe"]["einsatz"], D("40.00"))

    def test_offener_beleg_folgt_dem_aktuellen_ek(self):
        re = self.rechnung((self.einrichtung, "1", "50"), abschliessen=False)
        self.assertIsNone(re.positionen.get().ek_fest)
        self.kosten("25")
        self.assertEqual(Beleg.objects.get(pk=re.pk).ek_und_marge()[0], D("25.00"))

    def test_altbeleg_ohne_festen_ek_rechnet_mit_heutigem_ek(self):
        re = self.rechnung((self.einrichtung, "1", "50"))
        Position.objects.filter(beleg=re).update(ek_fest=None)  # wie eine vor 0.62.50 abgeschlossene Rechnung
        self.kosten("30")
        self.assertEqual(Beleg.objects.get(pk=re.pk).kalkulation()["ek"], D("30.00"))
        heute = timezone.localdate()
        self.assertEqual(auswertungen.rohertrag_kunden(self.m, date(heute.year, 1, 1), heute)["summe"]["einsatz"], D("30.00"))

    def test_gutschrift_uebernimmt_den_ek_der_rechnung(self):
        re = self.rechnung((self.einrichtung, "2", "50"))
        self.kosten("35")
        gs = re.gutschrift_erzeugen(ruecknahme=Ruecknahme.LAGER)
        gs.abschliessen()
        self.assertEqual(gs.positionen.get().ek_fest, D("20"))
        heute = timezone.localdate()
        # Rechnung 2 × 20 = 40, Gutschrift mit Rücknahme −40: Wareneinsatz 0, obwohl die Kosten inzwischen 35 sind
        self.assertEqual(auswertungen.rohertrag_kunden(self.m, date(heute.year, 1, 1), heute)["summe"]["einsatz"], D("0.00"))

    def test_kopie_einer_abgeschlossenen_rechnung_startet_ohne_festen_ek(self):
        re = self.rechnung((self.einrichtung, "1", "50"))
        gs = re.gutschrift_erzeugen()
        self.assertIsNone(gs.positionen.get().ek_fest)  # erst der Abschluss schreibt fest
