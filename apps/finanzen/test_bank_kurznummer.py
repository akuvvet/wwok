"""Bankabgleich: Kunden schreiben oft nur die Zählnummer der Rechnung (519098, Re. 519098, R2026-519098)."""
from datetime import date
from decimal import Decimal as D

from django.test import TestCase

from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde, Zahlungsbedingung
from apps.verkauf.models import Beleg, Belegart, Position

from . import bank, services
from .models import Bankumsatz

KOPF = "Buchungstag;Name;Verwendungszweck;Betrag\n"


class KurznummerTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.kunde = Kunde.objects.create(nummer="40605", name1="Kunde GmbH")
        self.zb = Zahlungsbedingung.objects.create(bezeichnung="10 Tage kurz", tage_netto=10)

    def rechnung(self, nummer, netto="24.00", mandant=None):
        r = Beleg.objects.create(mandant=mandant or self.m, art=Belegart.RECHNUNG, kunde=self.kunde, zahlungsbedingung=self.zb)
        Position.objects.create(beleg=r, bezeichnung="Dienst", einzelpreis=D(netto))
        r.abschliessen()
        Beleg.objects.filter(pk=r.pk).update(nummer=nummer)
        r.refresh_from_db()
        return r

    def einlesen(self, *zeilen, mandant=None):
        text = KOPF + "".join(f"08.12.2026;Kunde GmbH;{zweck};{betrag}\n" for zweck, betrag in zeilen)
        return bank.importiere(mandant or self.m, "a.csv", text.encode("cp1252"))

    def test_schreibweisen_ohne_re_werden_bei_passendem_betrag_gebucht(self):
        for i, zweck in enumerate(("R2026-5190{} 28.56 //", "5190{}", "Re. 5190{} Knd.16361", "RG-Nr. 5190{} Kd-Nr. 40278",
                                   "40410Nr.5190{}/16.11.2026", "Rg 5190{} vom 25.09.206 Kd-Nr.: 5190{}")):
            nr = 10 + i
            r = self.rechnung(f"RE2026-5190{nr}")
            self.assertEqual(self.einlesen((zweck.replace("{}", str(nr)), "28,56"))["automatisch"], 1, zweck)
            self.assertEqual(services.offen(r), D("0.00"), zweck)

    def test_mehrere_nummern_summe_passt(self):
        a, b = self.rechnung("RE2026-519087"), self.rechnung("RE2026-519088")
        self.assertEqual(self.einlesen(("519087,519088", "57,12"))["automatisch"], 1)
        self.assertEqual((services.offen(a), services.offen(b)), (D("0.00"), D("0.00")))

    def test_betrag_passt_nicht_bleibt_vorschlag(self):
        r = self.rechnung("RE2026-519098")
        self.assertEqual(self.einlesen(("519098", "20,00"))["automatisch"], 0)
        u = Bankumsatz.objects.get()
        self.assertEqual((u.status, u.vorschlag, services.offen(r)), (Bankumsatz.OFFEN, r, D("28.56")))

    def test_zweite_zahl_im_text_ist_zufaellig_eine_andere_rechnung(self):
        r = self.rechnung("RE2026-519098")
        andere = self.rechnung("RE2026-040605", "100.00")  # Kundennummer 40605 im Text
        self.assertEqual(self.einlesen(("519098 / 40605 vom 03.12.2026", "28,56"))["automatisch"], 1)
        self.assertEqual((services.offen(r), services.offen(andere)), (D("0.00"), D("119.00")))

    def test_zwei_rechnungen_gleicher_betrag_keine_summe_bleibt_vorschlag(self):
        a, b = self.rechnung("RE2026-519087"), self.rechnung("RE2026-519088")
        self.assertEqual(self.einlesen(("519087 519088", "28,56"))["automatisch"], 0)
        self.assertEqual((services.offen(a), services.offen(b), Bankumsatz.objects.get().vorschlag), (D("28.56"), D("28.56"), a))

    def test_keine_treffer_in_laengeren_zahlen_iban_oder_kurzen_nummern(self):
        self.rechnung("RE2026-519098")
        self.rechnung("RE2026-00012")
        self.rechnung("RE2026-02026")
        zeilen = [("Vertrag 15190981", "28,56"), ("5190987", "28,56"), ("IBAN DE12 5190 9800 0000 0000 00", "28,56"),
                  ("Rechnung 12 vom 03.12.2026", "28,56"), ("Abo 2026", "28,56")]
        self.assertEqual(self.einlesen(*zeilen)["automatisch"], 0)
        self.assertFalse(Bankumsatz.objects.filter(vorschlag__isnull=False).exists())
        self.assertEqual(self.einlesen(("Rechnung 00012", "28,56"))["automatisch"], 1)  # mit führenden Nullen eindeutig

    def test_bezahlte_rechnung_und_anderer_mandant_zaehlen_nicht(self):
        r = self.rechnung("RE2026-519098")
        self.rechnung("RE2026-519099", mandant=self.zone)
        self.assertEqual(self.einlesen(("519098", "28,56"))["automatisch"], 1)
        self.assertEqual(self.einlesen(("519098 nochmal", "28,56"), ("519099", "28,56"))["automatisch"], 0)
        self.assertEqual(services.offen(r), D("0.00"))
        self.assertEqual(Bankumsatz.objects.filter(status=Bankumsatz.OFFEN, vorschlag__isnull=True).count(), 2)

    def test_volle_nummer_bleibt_wie_bisher_teilzahlung(self):
        r = self.rechnung("RE2026-519098")
        self.assertEqual(self.einlesen(("RE2026-519098", "10,00"))["automatisch"], 1)
        self.assertEqual(services.offen(r), D("18.56"))

    def test_vorschlaege_nachbuchen_bucht_schon_eingelesene_eingaenge(self):
        Bankumsatz.objects.create(mandant=self.m, buchungsdatum=date(2026, 12, 8), betrag=D("28.56"), name="Kunde GmbH",
                                  zweck="R2026-519098 28.56 //", pruefsumme="alt")
        r = self.rechnung("RE2026-519098")
        self.assertEqual(bank.vorschlaege_nachbuchen(self.m), 1)
        self.assertEqual(services.offen(r), D("0.00"))

    def test_hinweis_nennt_den_grund_fuer_den_vorschlag(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse
        r = self.rechnung("RE2026-519101")
        self.einlesen(("Rechnung RE2026-519101 vom 10.12.2026", "28,56"))  # gebucht
        self.einlesen(("RE2026-519101", "28,56"))  # derselbe Betrag noch einmal: Rechnung ist schon bezahlt
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x"))
        sitzung = self.client.session
        sitzung["mandant_id"] = self.m.pk
        sitzung.save()
        seite = self.client.get(reverse("finanzen:bank"))
        self.assertContains(seite, "RE2026-519101 ist schon bezahlt")
        self.assertNotContains(seite, "weicht davon ab")
        offen = self.rechnung("RE2026-519102")
        self.einlesen(("519102", "20,00"))
        self.assertContains(self.client.get(reverse("finanzen:bank")), "RE2026-519102 ist mit 28,56 € offen")
        self.assertEqual(services.offen(r), D("0.00"))
