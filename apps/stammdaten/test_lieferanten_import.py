"""Lieferantenimport in der Verwaltung (Wunsch des Nutzers 01.12.2026): Lieferanten für beide Mandanten, unsere Kundennummer
je Mandant in eigener Spalte („Kundennummer OKAY“, „Kundennummer ZONE“), alles oder nichts."""
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.einkauf.models import Preislistenprofil
from apps.kern.models import Mandant

from .leistung_import import ImportFehler
from .lieferanten_import import importieren
from .models import Lieferant, LieferantMandant, Stammnummer


def csv_datei(*zeilen):
    return ("\r\n".join(";".join(str(w) for w in z) for z in zeilen)).encode("utf-8")


class LieferantenImportTest(TestCase):
    def setUp(self):
        self.okay = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")

    def kdnr(self, lf):
        return dict(LieferantMandant.objects.filter(lieferant=lf).values_list("mandant__kurzname", "unsere_kundennummer"))

    def test_kundennummer_je_mandant_und_beide_mandanten(self):
        kopf = ["Lieferantennummer", "Kurzname", "Name", "Ort", "Land", "E-Mail", "Webseite", "Mindestbestellwert",
                "Versandkosten", "Lieferzeit", "Kundennummer OKAY", "Kundennummer ZONE"]
        ergebnis = importieren("l.csv", csv_datei(
            kopf, ["70016", "Kosatec", "KOSATEC Computer GmbH", "Braunschweig", "Deutschland",
                   "a@kosatec.example, b@kosatec.example", "www.kosatec.example", "50", "9,90", "1", "24000", "23000"],
            ["70272", "API", "api GmbH", "Baesweiler", "", "", "", "", "", "", "", "88"]))
        self.assertEqual(ergebnis, {"neu": 2, "geaendert": 0, "gleich": 0, "ansprechpartner": 0})
        k = Lieferant.objects.get(nummer="70016")
        self.assertEqual((k.kurzname, k.land, k.email, k.email_weitere, k.webseite, k.mindestbestellwert, k.versandkosten,
                          k.lieferzeit_tage), ("Kosatec", "DE", "a@kosatec.example", "b@kosatec.example",
                                               "https://www.kosatec.example", D("50.00"), D("9.90"), 1))
        self.assertEqual(self.kdnr(k), {"OKAY": "24000", "ZONE": "23000"})
        self.assertEqual(self.kdnr(Lieferant.objects.get(nummer="70272")), {"OKAY": "", "ZONE": "88"})

    def test_aktualisieren_leere_zelle_bleibt_auch_mit_preislistenprofil(self):
        lf = Lieferant.objects.create(nummer="70016", name1="KOSATEC", ort="Braunschweig")
        Preislistenprofil.objects.create(lieferant=lf, name="Kosatec CSV", quelle="ftp", adresse="ftp.kosatec.test")
        LieferantMandant.objects.create(lieferant=lf, mandant=self.okay, unsere_kundennummer="24000")
        kopf = ["Nr", "Name", "Ort", "Kundennummer OKAY", "Kundennummer ZONE"]
        ergebnis = importieren("l.csv", csv_datei(kopf, ["70016", "", "", "", "23000"]))
        self.assertEqual(ergebnis["geaendert"], 1)
        lf.refresh_from_db()
        self.assertEqual((lf.name1, lf.ort), ("KOSATEC", "Braunschweig"))
        self.assertEqual(self.kdnr(lf), {"OKAY": "24000", "ZONE": "23000"})
        self.assertTrue(Preislistenprofil.objects.filter(lieferant=lf).exists())
        self.assertEqual(importieren("l.csv", csv_datei(kopf, ["70016", "KOSATEC", "", "24000", ""]))["gleich"], 1)

    def test_kundennummer_ohne_mandant_wird_abgewiesen(self):
        with self.assertRaisesMessage(ImportFehler, "Kundennummer OKAY"):
            importieren("l.csv", csv_datei(["Nummer", "Name", "Kundennummer"], ["1", "x", "24000"]))

    def test_fehler_alles_oder_nichts(self):
        kopf = ["Nummer", "Name", "ZB 1", "Land", "Lieferzeit", "E-Mail", "Versandkosten"]
        with self.assertRaises(ImportFehler) as f:
            importieren("l.csv", csv_datei(kopf, ["1", "Gut", "", "", "", "", ""], ["2", "x", "99", "", "", "", ""],
                                           ["3", "x", "", "Atlantis", "", "", ""], ["4", "x", "", "", "viel", "", ""],
                                           ["5", "x", "", "", "", "kaputt", ""], ["6", "x", "", "", "", "", "-5"],
                                           ["7", "", "", "", "", "", ""]))
        text = " ".join(f.exception.fehler)
        for teil in ("Zeile 3 (Lieferant 2): Zahlungsbedingung 99", "Zeile 4 (Lieferant 3): Land unbekannt",
                     "Zeile 5 (Lieferant 4): Spalte Lieferzeit", "Zeile 6 (Lieferant 5): E-Mail",
                     "Zeile 7 (Lieferant 6): Betrag ungültig", "Zeile 8 (Lieferant 7): Der Name fehlt"):
            self.assertIn(teil, text)
        self.assertFalse(Lieferant.objects.exists())

    def test_mention_lieferantenstamm(self):
        """Mention-Export (01.12.2026): keine Lieferantennummer, „Name 2“ = Firma, „Name 1“ = Person, „Name 3“ = Zusatz,
        zweite „Titel“-Spalte = Anrede (1 Herr, 2 Frau, 3 Firma, 0 keine), „Kunden-Nr.“ gilt für den gewählten Mandanten."""
        from .models import Anrede
        Anrede.objects.all().delete()  # Nummern wie auf dem Server
        for nr, name in ((1, "Herr"), (2, "Frau"), (3, "Firma")):
            Anrede.objects.create(nummer=nr, bezeichnung=name)
        Stammnummer.setzen(Stammnummer.Art.LIEFERANT, 1)
        kopf = ["Kunden-Nr.", "Name 2", "Name 3", "Titel", "Strasse", "Land", "PLZ", "Ort", "Web-Seite", "Bemerkung", "Hinweis",
                "Titel", "Name 1", "E-Mail", "Telefon 1", "Telefon 2", "Fax-Nr."]
        datei = csv_datei(
            kopf,
            ["107673", "JET Tankstellen Deutschland GmbH", "Jet Card Team", "3", "Caffamacherreihe 1", "Germany", "20355",
             "Hamburg", "www.jet.example", "", "", "1", "Jan Jet", "jan@jet.example", "040 1", "0170 1", "040 9"],
            ["", "DHL Vertriebs GmbH", "", "3", "Weg 1", "Deutschland", "53113", "Bonn", "", "", "", "2", "Petra Post",
             "petra@dhl.example", "", "", ""],
            ["", "DHL Vertriebs GmbH", "", "3", "Weg 1", "Deutschland", "53113", "Bonn", "", "", "", "0", "Paul Paket", "", "",
             "", ""],
            ["", "Shenzhen Parts Ltd", "", "3", "Road 8", "China", "", "Shenzhen", "", "", "", "3", "", "", "", "", ""])
        with self.assertRaisesMessage(ImportFehler, "Kundennummer OKAY"):  # ohne Mandant: unklar, wofür die Nummer gilt
            importieren("l.csv", datei)
        ergebnis = importieren("l.csv", datei, self.zone)
        self.assertEqual((ergebnis["neu"], ergebnis["ansprechpartner"]), (3, 3))
        jet = Lieferant.objects.get(name1="JET Tankstellen Deutschland GmbH")
        self.assertEqual((jet.nummer, jet.name2, jet.land, jet.webseite), ("1", "Jet Card Team", "DE", "https://www.jet.example"))
        self.assertEqual(self.kdnr(jet), {"OKAY": "", "ZONE": "107673"})
        ap = jet.ansprechpartner.get()
        self.assertEqual((ap.nachname, ap.anrede.bezeichnung, ap.email, ap.mobil, ap.hauptkontakt),
                         ("Jan Jet", "Herr", "jan@jet.example", "0170 1", True))
        dhl = Lieferant.objects.get(name1="DHL Vertriebs GmbH")
        self.assertEqual(sorted((a.nachname, str(a.anrede or "")) for a in dhl.ansprechpartner.all()),
                         [("Paul Paket", ""), ("Petra Post", "Frau")])
        china = Lieferant.objects.get(name1="Shenzhen Parts Ltd")
        self.assertEqual((china.land, china.ansprechpartner.count()), ("CN", 0))

    def test_mention_export_mit_lieferantennummer_und_anrede_spalten(self):
        """Mention-Export vom 01.12.2026: „Lieferanten-Nr.“ wird übernommen (die Nummer gewinnt), „Anrede-Firma“ ist die Anrede
        des Lieferanten, „Anrede-Ansprech“ die der Person, beide als Nummer der Anrede-Tabelle; Zahlart, BLZ und Konto-Nr.
        werden nicht gebraucht."""
        from .models import Anrede
        Anrede.objects.all().delete()  # Nummern wie auf dem Server
        for nr, name in ((1, "Herr"), (2, "Frau"), (3, "Firma")):
            Anrede.objects.create(nummer=nr, bezeichnung=name)
        kopf = ["Kunden-Nr.", "Name 2", "Name 3", "Anrede-Firma", "Strasse", "Land", "PLZ", "Ort", "Web-Seite", "Bemerkung",
                "Hinweis", "Anrede-Ansprech", "Name 1", "E-Mail", "Telefon 1", "Telefon 2", "Fax-Nr.", "IBAN", "BIC", "BLZ", "Bank",
                "Konto-Nr.", "Umsatzsteuer-ID", "Zahlart", "Zahlungsbedingung", "Lieferanten-Nr."]
        ergebnis = importieren("l.csv", csv_datei(
            kopf,
            ["", "Beispiel-Trading", "Max Beispiel", "0", "Weg 1", "Deutschland", "42719", "Solingen", "", "", "", "1",
             "Max Beispiel", "max@beispiel.example", "0157 1", "", "", "DE89370400440532013000", "COBADEFFXXX", "37040044",
             "Commerzbank", "532013000", "", "4", "", "70001"],
            ["", "Projekt Business GmbH", "", "1", "Str. 14", "Germany", "10969", "Berlin", "", "", "", "3", "Empfang",
             "info@projekt.example", "030 1", "", "030 9", "", "", "", "", "", "", "4", "", "70002"],
            ["000003", "Sezgin Beispiel", "", "0", "Hauptstr. 62", "Deutschland", "42651", "Solingen", "", "", "", "2", "", "",
             "", "", "", "", "", "10070024", "Deutsche Bank", "1057454", "", "4", "", "70004"]), self.okay)
        self.assertEqual((ergebnis["neu"], ergebnis["ansprechpartner"]), (3, 2))
        a = Lieferant.objects.get(nummer="70001")
        self.assertEqual((a.name1, a.name2, a.anrede, a.iban, a.bic, a.bank, a.kontoinhaber),
                         ("Beispiel-Trading", "Max Beispiel", None, "DE89370400440532013000", "COBADEFFXXX", "Commerzbank",
                          "Beispiel-Trading"))
        self.assertEqual(a.ansprechpartner.get().anrede.bezeichnung, "Herr")
        b = Lieferant.objects.get(nummer="70002")
        self.assertEqual((b.anrede.bezeichnung, b.ansprechpartner.get().anrede.bezeichnung), ("Herr", "Firma"))
        self.assertEqual(self.kdnr(Lieferant.objects.get(nummer="70004")), {"OKAY": "000003", "ZONE": ""})

    def test_mehrere_zeilen_einer_firma_werden_ansprechpartner(self):
        """Wunsch des Nutzers 01.12.2026: gleiche Nummer oder ohne Nummer gleicher Name = ein Lieferant mit Ansprechpartnern;
        die Nummer gewinnt; ohne Nummer die nächste freie Lieferantennummer."""
        Stammnummer.setzen(Stammnummer.Art.LIEFERANT, 80000)
        kopf = ["Lieferantennummer", "Name", "Strasse", "Vorname", "Nachname", "Telefon", "E-Mail", "Kundennummer OKAY"]
        ergebnis = importieren("l.csv", csv_datei(
            kopf,
            ["107673", "JET Tankstellen Deutschland GmbH", "Caffamacherreihe 1", "Jan", "Jet", "040 1", "a@jet.example", "J1"],
            ["107673", "JET Tankstellen Deutschland GmbH", "", "Ina", "Card", "040 2", "b@jet.example", ""],
            ["", "Casino Menüservice GmbH", "Giebel 30", "Kai", "Koch", "", "", ""],
            ["", "Casino Menüservice GmbH", "Giebel 30", "Lea", "Lange", "", "", ""],
            ["", "casino menüservice gmbh", "", "", "Mertens", "", "", ""],
            ["", "IDO-Verband e.V", "Uhlandstraße 1", "", "", "", "", ""],
            ["", "IDO-Verband e.V", "", "", "", "", "", ""]))
        self.assertEqual((ergebnis["neu"], ergebnis["ansprechpartner"]), (3, 5))
        jet = Lieferant.objects.get(nummer="107673")
        self.assertEqual(list(jet.ansprechpartner.order_by("nachname").values_list("vorname", "nachname", "telefon",
                                                                                     "hauptkontakt")),
                         [("Ina", "Card", "040 2", False), ("Jan", "Jet", "040 1", True)])
        self.assertEqual((jet.email, jet.email_weitere, self.kdnr(jet)["OKAY"]), ("a@jet.example", "b@jet.example", "J1"))
        casino = Lieferant.objects.get(name1="Casino Menüservice GmbH")
        self.assertEqual(casino.nummer, "80000")
        self.assertEqual(casino.ansprechpartner.count(), 3)
        ido = Lieferant.objects.get(name1="IDO-Verband e.V")
        self.assertEqual((ido.nummer, ido.strasse, ido.ansprechpartner.count()), ("80001", "Uhlandstraße 1", 0))
        # zweiter Lauf: ohne Nummer wird der vorhandene Lieferant mit dem Namen gefunden, nichts doppelt
        importieren("l.csv", csv_datei(kopf, ["", "Casino Menüservice GmbH", "Giebel 31", "Kai", "Koch", "", "", ""]))
        casino.refresh_from_db()
        self.assertEqual((Lieferant.objects.count(), casino.strasse, casino.ansprechpartner.count()), (3, "Giebel 31", 3))


@override_settings(SECURE_SSL_REDIRECT=False)
class LieferantenImportSeiteTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def test_knopf_hochladen_und_beispiel_rundweg(self):
        liste = reverse("admin:stammdaten_lieferant_changelist")
        self.assertContains(self.client.get(liste), reverse("admin:stammdaten_lieferant_import"))
        for format_ in ("csv", "xlsx"):
            datei = self.client.get(reverse("admin:stammdaten_lieferant_beispiel", args=[format_]))
            antwort = self.client.post(reverse("admin:stammdaten_lieferant_import"),
                                       {"datei": SimpleUploadedFile(f"b.{format_}", datei.content)}, follow=True)
            self.assertRedirects(antwort, liste)
            self.assertContains(antwort, "1 neu" if format_ == "csv" else "1 unverändert")
        lf = Lieferant.objects.get(nummer="70016")
        self.assertEqual(dict(lf.mandantendaten.values_list("mandant__kurzname", "unsere_kundennummer")),
                         {"OKAY": "24000", "ZONE": "23000"})
