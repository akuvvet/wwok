"""Seite „Auswertungen“: Zahlen an kleinen Beispieldaten nachgerechnet, Gutschriften, zwei Mandanten, Excel."""
import io
from datetime import date, datetime, timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from openpyxl import load_workbook

from apps.kern import auswertungen, dashboard
from apps.kern.models import Mandant
from apps.lager.models import Bewegungsart, Lagerbewegung
from apps.stammdaten.models import Artikel, Artikeltyp, Kategorie, Kunde, Steuersatz
from apps.verkauf.models import Beleg, Belegart, Position, Ruecknahme

HEUTE = date(2026, 3, 31)
JAHR = (date(2026, 1, 1), HEUTE)


@override_settings(SECURE_SSL_REDIRECT=False)
class AuswertungenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.fremd = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.kunde = Kunde.objects.create(nummer="1", name1="Kunde GmbH")
        self.zweiter = Kunde.objects.create(nummer="2", name1="=Zweiter AG")
        self.steuer = Steuersatz.objects.get_or_create(bezeichnung="19", defaults={"prozent": D("19")})[0]
        self.kategorie = Kategorie.objects.create(name="Zubehör")
        self.maus = Artikel.objects.create(steuersatz=self.steuer, nummer="M1", bezeichnung="Maus", ek_manuell=D("6"), kategorie=self.kategorie)
        self.kabel = Artikel.objects.create(steuersatz=self.steuer, nummer="K1", bezeichnung="Kabel", ek_manuell=D("1.50"))
        self.user = get_user_model().objects.create_user("a", "a@a.de", "x" * 14)
        self.client.force_login(self.user)

    def mandant_waehlen(self, mandant=None):
        s = self.client.session
        s["mandant_id"] = (mandant or self.m).pk
        s.save()

    def beleg(self, positionen, art=Belegart.RECHNUNG, tag=HEUTE, kunde=None, mandant=None, abgeschlossen=True,
              ruecknahme="", **extra):
        """positionen: (Artikel oder None, Menge, Preis); Summen wie beim Rechnen des Belegs."""
        b = Beleg.objects.create(mandant=mandant or self.m, art=art, kunde=kunde or self.kunde, belegdatum=tag, **extra)
        for artikel, menge, preis in positionen:
            p = Position.objects.create(beleg=b, artikel=artikel, bezeichnung=artikel.bezeichnung if artikel else "frei",
                                        menge=D(menge), einzelpreis=D(preis))
            if ruecknahme:
                Position.objects.filter(pk=p.pk).update(ruecknahme=ruecknahme)
        b.berechne()
        Beleg.objects.filter(pk=b.pk).update(abgeschlossen=abgeschlossen)
        b.refresh_from_db()
        return b

    def nach_name(self, bericht):
        return {z["name"]: z for z in bericht["zeilen"]}

    # --- Rohertrag ---
    def test_rohertrag_je_kunde_wie_kalkulation_und_dashboard(self):
        re = self.beleg([(self.maus, "2", "10"), (self.kabel, "3", "4")], versandkosten=D("5"))
        self.beleg([(self.maus, "1", "10")], Belegart.GUTSCHRIFT, ruecknahme=Ruecknahme.LAGER)
        self.beleg([(self.kabel, "1", "4")], kunde=self.zweiter)
        bericht = auswertungen.rohertrag_kunden(self.m, *JAHR)
        z = self.nach_name(bericht)["Kunde GmbH"]
        # Rechnung 20 + 12 + 5 = 37, EK 12 + 4,50 = 16,50; Gutschrift 10 mit EK 6 zurück
        self.assertEqual((z["umsatz"], z["einsatz"], z["rohertrag"], z["marge"]), (D("27.00"), D("10.50"), D("16.50"), D("61.11")))
        kalk = re.kalkulation()
        self.assertEqual(kalk["rohertrag"], D("37.00") - D("16.50"))
        self.assertEqual(bericht["summe"]["umsatz"], dashboard.umsatz(self.m, *JAHR)["netto"])
        self.assertEqual(bericht["summe"]["einsatz"], D("12.00"))
        self.assertFalse(z["luecke"])

    def test_gutschrift_ohne_ware_zurueck_mindert_nur_den_umsatz(self):
        self.beleg([(self.maus, "2", "10")])
        self.beleg([(self.maus, "1", "3")], Belegart.GUTSCHRIFT, ruecknahme=Ruecknahme.KEINE)
        z = auswertungen.rohertrag_kunden(self.m, *JAHR)["zeilen"][0]
        self.assertEqual((z["umsatz"], z["einsatz"], z["rohertrag"]), (D("17.00"), D("12.00"), D("5.00")))

    def test_entwurf_proforma_und_fremder_mandant_zaehlen_nicht(self):
        self.beleg([(self.maus, "1", "10")])
        self.beleg([(self.maus, "5", "10")], abgeschlossen=False)
        self.beleg([(self.maus, "5", "10")], Belegart.PROFORMA)
        self.beleg([(self.maus, "7", "10")], mandant=self.fremd)
        self.beleg([(self.maus, "9", "10")], tag=date(2025, 12, 31))
        for bericht in (auswertungen.rohertrag_kunden(self.m, *JAHR), auswertungen.rohertrag_artikel(self.m, *JAHR),
                        auswertungen.rohertrag_warengruppen(self.m, *JAHR)):
            self.assertEqual((bericht["summe"]["umsatz"], bericht["summe"]["einsatz"]), (D("10.00"), D("6.00")))

    def test_artikel_und_warengruppe_mit_nebenkosten_rabatt_und_freier_position(self):
        self.beleg([(self.maus, "2", "10"), (None, "1", "8")], versandkosten=D("5"), rabatt_prozent=D("10"))
        artikel = auswertungen.rohertrag_artikel(self.m, *JAHR)
        zeilen = self.nach_name(artikel)
        self.assertEqual((zeilen["Maus"]["umsatz"], zeilen["Maus"]["einsatz"], zeilen["Maus"]["stueck"]),
                         (D("18.00"), D("12.00"), D("2.000")))
        self.assertTrue(zeilen["Freie Positionen (ohne Artikel)"]["luecke"])
        self.assertEqual(zeilen[auswertungen.NEBENKOSTEN_ZEILE]["umsatz"], D("5.00"))
        self.assertEqual(artikel["summe"]["umsatz"], D("30.20"))
        gruppen = self.nach_name(auswertungen.rohertrag_warengruppen(self.m, *JAHR))
        self.assertEqual(gruppen["Zubehör"]["rohertrag"], D("6.00"))
        self.assertEqual(sum(g["umsatz"] for g in gruppen.values()), D("30.20"))

    def test_preiseinheit_wird_nicht_ganzzahlig_geteilt(self):
        b = self.beleg([(self.kabel, "1", "50")], abgeschlossen=False)
        Position.objects.filter(beleg=b).update(preiseinheit=100)
        b.berechne()
        Beleg.objects.filter(pk=b.pk).update(abgeschlossen=True)
        z = self.nach_name(auswertungen.rohertrag_artikel(self.m, *JAHR))["Kabel"]
        self.assertEqual(z["umsatz"], D("0.50"))

    def test_gruppe_zaehlt_ueber_ihre_unterpositionen(self):
        pc = Artikel.objects.create(steuersatz=self.steuer, nummer="G1", bezeichnung="PC", typ=Artikeltyp.G)
        b = self.beleg([(pc, "2", "100")], abgeschlossen=False)
        kopf = b.positionen.get()
        for artikel, menge in ((self.maus, "2"), (self.kabel, "4")):
            Position.objects.create(beleg=b, artikel=artikel, bezeichnung=artikel.bezeichnung, menge=D(menge), einzelpreis=D("0"),
                                    gruppe=kopf)
        Beleg.objects.filter(pk=b.pk).update(abgeschlossen=True)
        zeilen = auswertungen.rohertrag_artikel(self.m, *JAHR)["zeilen"]
        self.assertEqual([(z["name"], z["umsatz"], z["einsatz"]) for z in zeilen], [("PC", D("200.00"), D("18.00"))])
        b.refresh_from_db()
        self.assertEqual(b.kalkulation()["ek"], D("18.00"))

    # --- Vorjahr ---
    def test_vorjahresvergleich_je_monat(self):
        self.beleg([(self.maus, "3", "10")], tag=date(2026, 1, 15))
        self.beleg([(self.maus, "1", "10")], tag=date(2025, 1, 20))
        self.beleg([(self.maus, "1", "10")], tag=date(2025, 3, 31))
        bericht = auswertungen.vorjahresvergleich(self.m, *JAHR)
        januar, februar, maerz = bericht["zeilen"]
        self.assertEqual((januar["umsatz"], januar["vumsatz"], januar["dumsatz"]), (D("30.00"), D("10.00"), D("200.00")))
        self.assertEqual((januar["rohertrag"], januar["vrohertrag"]), (D("12.00"), D("4.00")))
        self.assertIsNone(februar["dumsatz"])
        self.assertEqual(maerz["vumsatz"], D("10.00"))
        self.assertEqual(bericht["summe"]["vumsatz"], D("20.00"))

    def test_zeitraeume_an_monatsgrenzen(self):
        self.assertEqual(auswertungen.vorjahreszeitraum(date(2029, 1, 1), date(2029, 2, 28))[1], date(2028, 2, 29))
        self.assertEqual(auswertungen.monate_zurueck(date(2026, 3, 31), 1), date(2026, 2, 28))

    # --- Ladenhüter und Kunden ohne Umsatz ---
    def lager(self, artikel, menge, tag, art=Bewegungsart.ANFANGSBESTAND, mandant=None):
        Lagerbewegung.objects.create(mandant=mandant or self.m, artikel=artikel, menge=D(menge), art=art,
                                     zeitpunkt=timezone.make_aware(datetime(tag.year, tag.month, tag.day, 12)))

    def test_ladenhueter(self):
        alt = HEUTE - timedelta(days=200)
        self.lager(self.maus, "5", alt)
        self.lager(self.kabel, "2", alt)
        self.lager(self.kabel, "3", alt, mandant=self.fremd)
        self.beleg([(self.maus, "1", "10")], tag=alt)
        self.beleg([(self.kabel, "1", "4")], Belegart.LIEFERSCHEIN, tag=HEUTE - timedelta(days=10))
        bericht = auswertungen.ladenhueter(self.m, 180, HEUTE)
        self.assertEqual([(z["name"], z["bestand"], z["lagerwert"], z["verkauf"]) for z in bericht["zeilen"]],
                         [("Maus", D("5"), D("30.00"), alt)])
        self.assertEqual(bericht["summe"]["lagerwert"], D("30.00"))
        self.assertEqual(len(auswertungen.ladenhueter(self.m, 5, HEUTE)["zeilen"]), 2)
        self.assertEqual(auswertungen.ladenhueter(self.m, 365, HEUTE)["zeilen"], [])

    def test_kunden_ohne_umsatz(self):
        self.beleg([(self.maus, "2", "10")], tag=date(2025, 8, 1))
        self.beleg([(self.maus, "1", "10")], Belegart.ANGEBOT, tag=date(2026, 2, 1))
        self.beleg([(self.maus, "1", "10")], tag=date(2026, 3, 1), kunde=self.zweiter)
        self.beleg([(self.maus, "1", "10")], tag=date(2026, 3, 1), mandant=self.fremd)
        bericht = auswertungen.kunden_ohne_umsatz(self.m, 6, HEUTE)
        self.assertEqual([z["name"] for z in bericht["zeilen"]], ["Kunde GmbH"])
        z = bericht["zeilen"][0]
        self.assertEqual((z["rechnung"], z["umsatz"], z["beleg_am"]), (date(2025, 8, 1), D("20.00"), date(2026, 2, 1)))

    # --- Seite und Excel ---
    def test_alle_berichte_laden_mit_excel(self):
        heute = timezone.localdate()
        self.beleg([(self.maus, "2", "10")], tag=heute, kunde=self.zweiter)
        self.beleg([(self.maus, "1", "10")], tag=heute - timedelta(days=400))
        self.lager(self.kabel, "2", heute)
        self.mandant_waehlen()
        for name, _ in auswertungen.BERICHTE:
            with self.subTest(name):
                antwort = self.client.get(reverse("auswertungen"), {"bericht": name})
                self.assertContains(antwort, "Summe")
                datei = self.client.get(reverse("auswertungen"), {"bericht": name, "export": "xlsx"})
                self.assertIn(".xlsx", datei["Content-Disposition"])
                blatt = load_workbook(io.BytesIO(datei.content)).active
                self.assertEqual(blatt.cell(row=blatt.max_row, column=1).value, "Summe")
                self.assertEqual(blatt.max_row, antwort.context["anzahl"] + 2)

    def test_excel_hat_zahlen_und_keine_formeln(self):
        self.beleg([(self.maus, "2", "10")], kunde=self.zweiter)
        self.mandant_waehlen()
        datei = self.client.get(reverse("auswertungen"), {"von": "2026-01-01", "bis": "2026-03-31", "export": "xlsx"})
        blatt = load_workbook(io.BytesIO(datei.content)).active
        self.assertEqual((blatt["B2"].value, blatt["B2"].data_type), ("=Zweiter AG", "s"))
        self.assertEqual((blatt["C2"].value, blatt["E2"].value), (20, 8))

    def test_sortierung_und_ungueltige_eingaben(self):
        self.beleg([(self.maus, "1", "10")])
        self.beleg([(self.maus, "9", "10")], kunde=self.zweiter)
        self.mandant_waehlen()
        url = reverse("auswertungen")
        zeitraum = {"von": "2026-01-01", "bis": "2026-03-31"}
        antwort = self.client.get(url, {**zeitraum, "sort": "umsatz"})
        self.assertEqual([z[1]["wert"] for z in antwort.context["zeilen"]], ["Kunde GmbH", "=Zweiter AG"])
        antwort = self.client.get(url, {"von": "2026-05-01", "bis": "2026-01-01", "sort": "x", "bericht": "nix", "tage": "a"})
        self.assertContains(antwort, "Zeitraum ungültig")
        self.assertEqual((antwort.context["bericht"], antwort.context["sort"], antwort.context["tage"]), ("kunden", "-rohertrag", 180))

    def test_mandant_trennt_und_login_noetig(self):
        self.beleg([(self.maus, "1", "10")], tag=timezone.localdate())
        self.mandant_waehlen(self.fremd)
        self.assertNotContains(self.client.get(reverse("auswertungen")), "Kunde GmbH")
        self.client.logout()
        self.assertIn("login", self.client.get(reverse("auswertungen"))["Location"])
