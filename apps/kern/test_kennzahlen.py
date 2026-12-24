"""Seite „Kennzahlen“ (Wunsch des Nutzers 25.12.2026): Zahlen an kleinen Beispieldaten nachgerechnet, Stichtagswerte,
Mandantentrennung und Seite."""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.einkauf.models import Lieferantenrechnung, Wareneingang, WareneingangPosition
from apps.kern import kennzahlen as kz
from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Kunde, KundeMandant, Lieferant, Steuersatz, Zahlungsbedingung
from apps.verkauf.models import Beleg, Belegart, Position, Versand

HEUTE = date(2026, 3, 31)
MAERZ = (date(2026, 3, 1), HEUTE)


@override_settings(SECURE_SSL_REDIRECT=False)
class KennzahlenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.fremd = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.kunde = Kunde.objects.create(nummer="1", name1="Kunde GmbH")
        self.st = Steuersatz.objects.get_or_create(bezeichnung="19", defaults={"prozent": D("19")})[0]
        self.maus = Artikel.objects.create(steuersatz=self.st, nummer="M1", bezeichnung="Maus", ek_manuell=D("6"))
        self.ziel = Zahlungsbedingung.objects.create(bezeichnung="KZ 14 Tage", tage_netto=14, tage_mahnung=15)
        self.vorkasse = Zahlungsbedingung.objects.create(bezeichnung="KZ Vorkasse", tage_netto=0, tage_mahnung=1, vorkasse=True)
        self.lf = Lieferant.objects.create(nummer="70001", name1="Großhandel AG")
        self.client.force_login(get_user_model().objects.create_user("a", "a@a.de", "x" * 14))

    def beleg(self, menge, preis, art=Belegart.RECHNUNG, tag=HEUTE, mandant=None, abgeschlossen=True, **extra):
        b = Beleg.objects.create(mandant=mandant or self.m, art=art, kunde=self.kunde, belegdatum=tag, **extra)
        Position.objects.create(beleg=b, artikel=self.maus, bezeichnung="Maus", menge=D(menge), einzelpreis=D(preis))
        b.berechne()
        Beleg.objects.filter(pk=b.pk).update(abgeschlossen=abgeschlossen)
        b.refresh_from_db()
        return b

    def test_umsatz_mit_aufteilung_und_vorzeitraum(self):
        self.beleg("2", "10", zahlungsbedingung=self.ziel, versandart="DHL Paket")      # 20 netto, Versand
        self.beleg("1", "30", zahlungsbedingung=self.vorkasse, versandart="Abholung")   # 30 netto, Abholung
        self.beleg("1", "5", art=Belegart.GUTSCHRIFT, zahlungsbedingung=self.ziel)      # −5, ohne Angabe
        self.beleg("1", "100", abgeschlossen=False)                                    # Entwurf zählt nicht
        self.beleg("1", "40", tag=date(2026, 2, 10))                                   # Vorzeitraum (Februar, 31 Tage davor)
        self.beleg("1", "999", mandant=self.fremd)                                     # anderer Mandant
        u = kz.umsatz_block(self.m, *MAERZ)
        self.assertEqual((u["netto"], u["brutto"], u["rechnungen"], u["gutschriften"], u["gs_netto"]),
                         (D("45.00"), D("53.55"), 2, 1, D("5.00")))
        self.assertEqual(u["vorher"], D("40.00"))
        self.assertEqual((u["vorher_von"], u["vorher_bis"]), (date(2026, 1, 29), date(2026, 2, 28)))
        self.assertEqual({z["name"]: z["netto"] for z in u["zahlung"]}, {"KZ 14 Tage": D("15.00"), "KZ Vorkasse": D("30.00")})
        self.assertEqual({z["name"]: z["netto"] for z in u["weg"]},
                         {"Versand": D("20.00"), "Abholung / ohne Versand": D("30.00"), "ohne Angabe": D("-5.00")})
        self.assertEqual(u["rohertrag"], D("27.00"))  # 45 − 3 Mäuse à 6 €; Gutschrift ohne Rücknahme mindert nur den Umsatz

    def test_kreditlimit_und_offene_bestellungen(self):
        KundeMandant.objects.create(kunde=self.kunde, mandant=self.m, kreditlimit=D("50"))
        self.beleg("1", "50")  # 59,50 brutto offen > 50
        self.beleg("1", "10", art=Belegart.AUFTRAG, zahlungsbedingung=self.vorkasse)
        self.beleg("1", "20", art=Belegart.AUFTRAG)
        k = kz.kunden_block(self.m, HEUTE)
        self.assertEqual(k["ueber_limit_anzahl"], 1)
        self.assertEqual(k["ueber_limit_betrag"], D("9.50"))
        self.assertEqual((k["bestellungen"]["anzahl"], k["bestellungen"]["netto"]), (2, D("30.00")))
        self.assertEqual((k["vorkasse"]["anzahl"], k["vorkasse"]["netto"]), (1, D("10.00")))
        self.assertEqual(kz.kunden_block(self.fremd, HEUTE)["ueber_limit_anzahl"], 0)

    def test_wareneingaenge_ohne_rechnung_einkauf_und_versand(self):
        ohne = Wareneingang.objects.create(mandant=self.m, lieferant=self.lf, nummer="WE1", gebucht=True)
        WareneingangPosition.objects.create(wareneingang=ohne, artikel=self.maus, menge=D("3"), ek=D("6"))
        mit = Wareneingang.objects.create(mandant=self.m, lieferant=self.lf, nummer="WE2", gebucht=True)
        Wareneingang.objects.create(mandant=self.m, lieferant=self.lf, nummer="WE3")  # nicht gebucht
        r = Lieferantenrechnung.objects.create(mandant=self.m, lieferant=self.lf, rechnungsnummer="R1", datum=HEUTE, faellig=HEUTE,
                                               netto=D("100"), brutto=D("119"))
        r.wareneingaenge.add(mit)
        re = self.beleg("1", "10")
        Versand.objects.create(beleg=re, dienst="dhl", versendet_am=HEUTE)
        Versand.objects.create(beleg=re, dienst="dhl", versendet_am=date(2026, 2, 1))
        lf = kz.lieferanten_block(self.m, *MAERZ, HEUTE)
        self.assertEqual((lf["ohne_rechnung_anzahl"], lf["ohne_rechnung_wert"]), (1, D("18.00")))
        self.assertEqual((lf["einkauf"]["anzahl"], lf["einkauf"]["netto"]), (1, D("100.00")))
        v = kz.versand_block(self.m, *MAERZ)
        self.assertEqual((v["anzahl"], v["zeilen"][0]["name"]), (1, "DHL Paket"))

    def test_seite(self):
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.beleg("2", "10")
        r = self.client.get(reverse("kennzahlen"), {"von": "2026-03-01", "bis": "2026-03-31"})
        self.assertEqual(r.status_code, 200)
        for k in ("umsatz", "rohertrag", "zahlung", "weg", "posten", "kreditlimit", "bestellungen", "einkauf", "lieferanten",
                  "ohne_rechnung", "lager"):
            self.assertContains(r, f'data-kz="{k}"')
        self.assertContains(r, "20,00")
        self.assertContains(r, 'title="Kennzahlen"')  # Menüeintrag
        falsch = self.client.get(reverse("kennzahlen"), {"von": "2026-04-01", "bis": "2026-03-01"})
        self.assertContains(falsch, "Zeitraum ungültig")
