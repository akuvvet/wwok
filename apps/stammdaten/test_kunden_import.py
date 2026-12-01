"""Kundenimport in der Verwaltung (Wunsch des Nutzers 01.12.2026): Mention-Kundenstamm (je Zeile ein Kontakt), Kunden für
beide Mandanten, vorhandene werden aktualisiert, alles oder nichts."""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant

from .kunden_import import importieren
from .leistung_import import ImportFehler
from .models import Anrede, Ansprechpartner, Kunde, KundeMandant, Kundenart, Zahlungsbedingung

KOPF = ["Kunden-Nr.", "Lfd.Nr.", "Titel", "Name 1", "Name 2", "Name 3", "Strasse", "PLZ", "Ort", "Land", "Telefon 1", "E-Mail",
        "Kategorie", "Preis (1-6)", "Steuerart", "ZB 1", "IBAN", "Eingabedatum", "Limit", "Titel", "Online"]


def csv_datei(*zeilen):
    return ("\r\n".join(";".join(str(w) for w in z) for z in zeilen)).encode("utf-8")


class KundenImportTest(TestCase):
    def setUp(self):
        self.okay = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.zb = Zahlungsbedingung.objects.create(nummer=93, bezeichnung="Test 14 Tage", tage_netto=14)
        for nr, name in ((2, "Herr"), (3, "Frau")):
            Anrede.objects.get_or_create(bezeichnung=name, defaults={"nummer": nr})

    def test_mention_kundenstamm_mit_kontakten_fuer_beide_mandanten(self):
        ergebnis = importieren("k.csv", csv_datei(
            KOPF,
            ["40002", "2", "", "Erika Beispiel", "", "", "", "", "", "", "0212 2", "buha@muster.example", "", "", "", "", "", "",
             "", "2", "0"],
            ["40002", "1", "", "Max Muster", "Muster GmbH", "Abt. IT", "Weg 1", "42651", "Solingen", "Deutschland", "0212 1",
             "info@muster.example, chef@muster.example", "GK", "5", "1", "93", "DE89370400440532013000", "15.03.2019", "5000",
             "1", "1"],
            ["40003", "1", "", "Anna Privat", "", "", "Gasse 2", "1010", "Wien", "Österreich", "", "", "EK", "1", "", "", "", "",
             "", "", ""]))
        self.assertEqual((ergebnis["neu"], ergebnis["geaendert"], ergebnis["ansprechpartner"]), (2, 0, 3))
        k = Kunde.objects.get(nummer="40002")
        self.assertEqual((k.name1, k.name2, k.strasse, k.land, k.kundenart, k.preisstufe, k.steuerart, k.zahlungsbedingung),
                         ("Muster GmbH", "Abt. IT", "Weg 1", "DE", Kundenart.GEWERBLICH, 3, 1, self.zb))
        self.assertEqual((k.email, k.email_weitere), ("info@muster.example", "chef@muster.example, buha@muster.example"))
        self.assertEqual((k.kontoinhaber, k.erstkontakt), ("Muster GmbH", date(2019, 3, 15)))
        # beide Mandanten, Kreditlimit bei beiden
        self.assertEqual(sorted(KundeMandant.objects.filter(kunde=k).values_list("mandant__kurzname", "kreditlimit")),
                         [("OKAY", D("5000.00")), ("ZONE", D("5000.00"))])
        haupt = Ansprechpartner.objects.get(kunde=k, hauptkontakt=True)
        self.assertEqual((haupt.nachname, haupt.anrede.bezeichnung, haupt.shop_zugang), ("Max Muster", "Herr", True))
        self.assertEqual(Ansprechpartner.objects.get(kunde=k, nachname="Erika Beispiel").anrede.bezeichnung, "Frau")
        privat = Kunde.objects.get(nummer="40003")
        self.assertEqual((privat.name1, privat.land, privat.kundenart), ("Anna Privat", "AT", Kundenart.ENDKUNDE))
        self.assertEqual(KundeMandant.objects.filter(kunde=privat).count(), 2)

    def test_aktualisieren_leere_zelle_bleibt_und_unveraendert(self):
        kopf = ["Kunden-Nr.", "Name 1", "Ort", "Telefon 1"]
        importieren("k.csv", csv_datei(kopf, ["50001", "Alt GmbH", "Köln", "0221 1"]))
        ergebnis = importieren("k.csv", csv_datei(kopf, ["50001", "", "Bonn", ""]))
        self.assertEqual((ergebnis["neu"], ergebnis["geaendert"]), (0, 1))
        k = Kunde.objects.get(nummer="50001")
        self.assertEqual((k.name1, k.ort, k.telefon), ("Alt GmbH", "Bonn", "0221 1"))
        ergebnis = importieren("k.csv", csv_datei(kopf, ["50001", "Alt GmbH", "Bonn", ""]))
        self.assertEqual((ergebnis["geaendert"], ergebnis["gleich"]), (0, 1))

    def test_fehler_alles_oder_nichts(self):
        kopf = ["Kunden-Nr.", "Name 1", "Kategorie", "ZB 1", "Land", "Steuerart", "E-Mail", "Online"]
        with self.assertRaises(ImportFehler) as f:
            importieren("k.csv", csv_datei(kopf, ["60001", "Gut", "", "", "", "", "", ""],
                                           ["60002", "x", "XX", "", "", "", "", ""],
                                           ["60003", "x", "", "99", "", "", "", ""],
                                           ["60004", "x", "", "", "Atlantis", "", "", ""],
                                           ["60005", "x", "", "", "", "4", "", ""],
                                           ["60006", "x", "", "", "", "", "keine-mail", ""],
                                           ["60007", "x", "", "", "", "", "", "7"],
                                           ["", "ohne Nummer", "", "", "", "", "", ""],
                                           ["60008", "", "", "", "", "", "", ""]))
        text = " ".join(f.exception.fehler)
        for teil in ("Zeile 3 (Kunde 60002): Kundenart unbekannt", "Zeile 4 (Kunde 60003): Zahlungsbedingung 99 gibt es nicht",
                     "Zeile 5 (Kunde 60004): Land unbekannt", "Zeile 6 (Kunde 60005): Steuerart muss 1, 2 oder 3 sein",
                     "Zeile 7 (Kunde 60006): E-Mail", "Zeile 8 (Kunde 60007): Spalte Online", "Zeile 9: Die Kundennummer fehlt",
                     "Zeile 10 (Kunde 60008): Name fehlt"):
            self.assertIn(teil, text)
        self.assertFalse(Kunde.objects.exists())

    def test_kopfzeile_ohne_kundennummer(self):
        with self.assertRaisesMessage(ImportFehler, "Kundennummer"):
            importieren("k.csv", csv_datei(["Name 1", "Ort"], ["x", "y"]))


@override_settings(SECURE_SSL_REDIRECT=False)
class KundenImportSeiteTest(TestCase):
    def setUp(self):
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()

    def test_knopf_hochladen_und_beispiel_rundweg(self):
        liste = reverse("admin:stammdaten_kunde_changelist")
        self.assertContains(self.client.get(liste), reverse("admin:stammdaten_kunde_import"))
        for format_ in ("csv", "xlsx"):
            datei = self.client.get(reverse("admin:stammdaten_kunde_beispiel", args=[format_]))
            antwort = self.client.post(reverse("admin:stammdaten_kunde_import"),
                                       {"datei": SimpleUploadedFile(f"b.{format_}", datei.content)}, follow=True)
            self.assertRedirects(antwort, liste)
            self.assertContains(antwort, "1 neu" if format_ == "csv" else "1 unverändert")
        k = Kunde.objects.get(nummer="10001")
        self.assertEqual((k.name1, k.ort, k.email_weitere), ("Muster GmbH", "Solingen", "buchhaltung@muster.example"))
        self.assertEqual(k.ansprechpartner.count(), 2)
