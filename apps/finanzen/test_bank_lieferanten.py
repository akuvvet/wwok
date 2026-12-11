"""Bankabgleich für Abbuchungen: Zahlungen an Lieferanten (Entscheidung des Nutzers 11.12.2026, README 18)."""
from datetime import date, timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.einkauf import services as einkauf
from apps.einkauf.models import Lieferantenrechnung, RechnungStatus, Zahlungslauf
from apps.kern.models import Mandant
from apps.stammdaten.models import Lieferant

from . import bank, bank_lieferanten
from .models import Bankumsatz

HEUTE = date.today()
KOPF = "Buchungstag;Name;IBAN;Verwendungszweck;Betrag\n"


@override_settings(SECURE_SSL_REDIRECT=False)
class BankLieferantenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", iban="DE02120300000000202051")
        self.zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.kos = Lieferant.objects.create(nummer="L1", name1="Kosatec Computer GmbH", kurzname="KOS", iban="DE89370400440532013000")
        self.api = Lieferant.objects.create(nummer="L2", name1="API Computerhandels GmbH", kurzname="API", iban="DE75512108001245126199")
        self.chef = get_user_model().objects.create_superuser("chef", password="x" * 14)
        self.client.force_login(self.chef)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def rechnung(self, nummer, brutto, lieferant=None, mandant=None, **zusatz):
        brutto = D(brutto)
        netto = (brutto / D("1.19")).quantize(D("0.01"))
        return Lieferantenrechnung.objects.create(mandant=mandant or self.m, lieferant=lieferant or self.kos, rechnungsnummer=nummer,
                                                  datum=HEUTE, faellig=HEUTE, netto=netto, steuer=brutto - netto, brutto=brutto, **zusatz)

    def einlesen(self, *zeilen, mandant=None, tag=None):
        """zeilen: (Name, Zweck, Betrag) – Betrag wie im Auszug, Abbuchung negativ."""
        tag = tag or HEUTE
        text = KOPF + "".join(f"{tag:%d.%m.%Y};{name};;{zweck};{betrag}\n" for name, zweck, betrag in zeilen)
        return bank.importiere(mandant or self.m, "a.csv", text.encode("cp1252"), self.chef)

    def umsatz(self, **filter_):
        return Bankumsatz.objects.get(**filter_) if filter_ else Bankumsatz.objects.get()

    def sepa(self, *rechnungen, teil=None):
        daten = {"auswahl": [r.pk for r in rechnungen], "ausfuehrung": HEUTE.isoformat()}
        daten.update({f"betrag_{r.pk}": b for r, b in (teil or {}).items()})
        antwort = self.client.post(reverse("einkauf:sepa"), daten)
        self.assertEqual(antwort.status_code, 200)
        return antwort

    # ---- automatisch: Rechnungsnummer und Betrag --------------------------------------------------
    def test_nummer_und_betrag_bucht_bezahlt_und_verknuepft_die_abbuchung(self):
        r = self.rechnung("RE-2026-4711", "119.00")
        ergebnis = self.einlesen(("Kosatec Computer GmbH", "SVWZ+RE 2026 4711 Danke", "-119,00"))
        self.assertEqual(ergebnis["automatisch"], 1)
        r.refresh_from_db()
        u = self.umsatz()
        self.assertEqual((r.status, r.bezahlt_am, r.bezahlter_betrag, r.bankumsatz), (RechnungStatus.BEZAHLT, HEUTE, D("119.00"), u))
        self.assertEqual(u.status, Bankumsatz.ZUGEORDNET)
        self.assertIn("aus dem Bankabgleich", r.historie)

    def test_skonto_wird_auch_einen_tag_nach_der_frist_erkannt(self):
        r = self.rechnung("RE-2026-4712", "100.00", skonto_prozent=D("2"), skonto_bis=HEUTE - timedelta(days=1))
        self.einlesen(("Kosatec", "RE-2026-4712 abzgl. 2% Skonto", "-98,00"))
        r.refresh_from_db()
        self.assertEqual((r.status, r.bezahlter_betrag), (RechnungStatus.BEZAHLT, D("98.00")))

    def test_exportierter_teilbetrag_wird_als_teilzahlung_gebucht(self):
        r = self.rechnung("RE-2026-4713", "119.00")
        self.sepa(r, teil={r: "50,00"})
        Zahlungslauf.objects.all().delete()  # hier zählt nur die Rechnungsnummer
        self.einlesen(("Kosatec", "RE RE-2026-4713", "-50,00"))
        r.refresh_from_db()
        self.assertEqual((r.status, r.teilgezahlt, r.zahlbetrag()), (RechnungStatus.OFFEN, D("50.00"), D("69.00")))
        self.assertEqual(self.umsatz().lieferantenteilzahlungen.get().betrag, D("50.00"))

    def test_mehrere_nummern_in_einer_ueberweisung(self):
        a, b = self.rechnung("RE-2026-0001", "119.00"), self.rechnung("RE-2026-0002", "81.00")
        self.einlesen(("Kosatec", "RE-2026-0001 und RE-2026-0002", "-200,00"))
        a.refresh_from_db(), b.refresh_from_db()
        self.assertEqual((a.bezahlter_betrag, b.bezahlter_betrag), (D("119.00"), D("81.00")))
        self.assertEqual(self.umsatz().lieferantenrechnungen.count(), 2)

    def test_nummer_steckt_nicht_in_laengerer_zahl_und_kurze_zahl_braucht_lieferant_oder_betrag(self):
        self.assertTrue(bank_lieferanten.nummer_im_text("RE-2026/4711", "svwz+re2026 47 11 x"))
        self.assertTrue(bank_lieferanten.nummer_im_text("12345", "RE12345"))
        self.assertFalse(bank_lieferanten.nummer_im_text("12345", "KD 512345"))
        self.assertFalse(bank_lieferanten.nummer_im_text("123", "RE 123"))  # zu kurz
        self.rechnung("2026", "500.00")
        self.einlesen(("Stadtwerke", "Abschlag 12/2026", "-80,00"))  # „2026“ steht zufällig im Text
        self.assertEqual(self.umsatz().status, Bankumsatz.IGNORIERT)

    def test_gleiche_nummer_bei_zwei_lieferanten_entscheidet_der_empfaenger(self):
        a, b = self.rechnung("100234", "119.00", self.kos), self.rechnung("100234", "119.00", self.api)
        self.einlesen(("API Computerhandels GmbH", "Rechnung 100234", "-119,00"))
        a.refresh_from_db(), b.refresh_from_db()
        self.assertEqual((a.status, b.status), (RechnungStatus.OFFEN, RechnungStatus.BEZAHLT))

    # ---- Vorschlag statt Buchung ---------------------------------------------------------------
    def test_anderer_betrag_bleibt_vorschlag(self):
        r = self.rechnung("RE-2026-4714", "119.00")
        ergebnis = self.einlesen(("Kosatec", "RE-2026-4714", "-100,00"))
        r.refresh_from_db()
        u = self.umsatz()
        self.assertEqual((ergebnis["automatisch"], r.status, u.status), (0, RechnungStatus.OFFEN, Bankumsatz.OFFEN))
        seite = self.client.get(reverse("finanzen:bank"))
        self.assertContains(seite, "RE-2026-4714 · offen 119,00 € (Vorschlag)")
        self.assertContains(seite, "Als Lieferantenzahlung buchen")

    def test_ohne_nummer_lieferant_und_betrag_ist_nur_vorschlag(self):
        r = self.rechnung("RE-2026-4715", "119.00")
        self.einlesen(("KOSATEC COMPUTER GMBH", "Kd-Nr. 24000 Lastschrift", "-119,00"))
        r.refresh_from_db()
        self.assertEqual((r.status, self.umsatz().status), (RechnungStatus.OFFEN, Bankumsatz.OFFEN))
        self.assertEqual(bank_lieferanten.pruefen(self.umsatz())["vorschlag"], [r])

    def test_zahlsperre_wird_nicht_automatisch_gebucht_von_hand_schon(self):
        r = self.rechnung("RE-2026-4716", "119.00")
        einkauf.zahlsperre_setzen(r, "Ware reklamiert", self.chef)
        self.einlesen(("Kosatec", "RE-2026-4716", "-119,00"))
        u = self.umsatz()
        self.assertEqual(u.status, Bankumsatz.OFFEN)
        self.client.post(reverse("finanzen:bank_zuordnen", args=[u.pk]), {"lieferantenzahlung": f"re:{r.pk}"})
        r.refresh_from_db()
        self.assertEqual((r.status, r.zahlsperre), (RechnungStatus.BEZAHLT, False))

    def test_sonstige_abbuchung_bleibt_ignoriert_und_eingaenge_unberuehrt(self):
        self.rechnung("RE-2026-4717", "119.00")
        self.einlesen(("Vermieter", "Miete Dezember", "-900,00"), ("Kosatec", "RE-2026-4717", "119,00"))
        self.assertEqual(self.umsatz(betrag__lt=0).status, Bankumsatz.IGNORIERT)
        self.assertEqual(self.umsatz(betrag__gt=0).status, Bankumsatz.OFFEN)  # ein Eingang ist keine Zahlung an den Lieferanten
        self.assertEqual(Lieferantenrechnung.objects.get().status, RechnungStatus.OFFEN)

    def test_mandanten_sind_getrennt(self):
        r = self.rechnung("RE-2026-4718", "119.00", mandant=self.zone)
        self.einlesen(("Kosatec", "RE-2026-4718", "-119,00"))
        r.refresh_from_db()
        self.assertEqual((r.status, self.umsatz().status), (RechnungStatus.OFFEN, Bankumsatz.IGNORIERT))
        u = self.umsatz()
        Bankumsatz.objects.filter(pk=u.pk).update(status=Bankumsatz.OFFEN)
        antwort = self.client.post(reverse("finanzen:bank_zuordnen", args=[u.pk]), {"lieferantenzahlung": f"re:{r.pk}"})
        self.assertIn("nicht gefunden", " ".join(str(m) for m in get_messages(antwort.wsgi_request)))
        r.refresh_from_db()
        self.assertEqual(r.status, RechnungStatus.OFFEN)

    # ---- Sammelüberweisung ---------------------------------------------------------------------
    def test_sepa_export_wird_gemerkt_und_summe_bucht_alle_rechnungen(self):
        a, b, c = self.rechnung("A-1", "119.00"), self.rechnung("B-2", "81.00", self.api), self.rechnung("C-3", "300.00")
        self.sepa(a, b, c, teil={c: "100,00"})
        lauf = Zahlungslauf.objects.get()
        self.assertEqual((lauf.summe, lauf.posten.count(), lauf.referenz[:8]), (D("300.00"), 3, "WWOKOKAY"))
        ergebnis = self.einlesen(("", "SAMMELUEBERWEISUNG 3 POSTEN", "-300,00"))
        self.assertEqual(ergebnis["automatisch"], 1)
        for r in (a, b, c):
            r.refresh_from_db()
        self.assertEqual((a.status, b.status, c.status), (RechnungStatus.BEZAHLT, RechnungStatus.BEZAHLT, RechnungStatus.OFFEN))
        self.assertEqual((c.teilgezahlt, c.zahlbetrag()), (D("100.00"), D("200.00")))
        lauf.refresh_from_db()
        self.assertEqual(lauf.bankumsatz, self.umsatz())
        self.assertContains(self.client.get(reverse("finanzen:bank") + "?status=zugeordnet"), "Teilzahlung")

    def test_summe_passt_aber_datum_weit_weg_oder_rechnung_schon_bezahlt_bucht_nicht(self):
        a, b = self.rechnung("A-1", "119.00"), self.rechnung("B-2", "81.00")
        self.sepa(a, b)
        Zahlungslauf.objects.update(ausfuehrung=HEUTE - timedelta(days=40))
        self.einlesen(("", "SAMMLER", "-200,00"))
        self.assertEqual(self.umsatz().status, Bankumsatz.OFFEN)  # als Vorschlag wählbar
        self.assertContains(self.client.get(reverse("finanzen:bank")), "SEPA-Export vom")
        Bankumsatz.objects.all().delete()
        Zahlungslauf.objects.update(ausfuehrung=HEUTE)
        einkauf.rechnung_bezahlt_buchen(a, D("119.00"), HEUTE, self.chef)  # eine Rechnung des Exports wurde von Hand bezahlt
        self.einlesen(("", "SAMMLER", "-200,00"))
        b.refresh_from_db()
        self.assertEqual((b.status, self.umsatz().status), (RechnungStatus.EXPORTIERT, Bankumsatz.IGNORIERT))

    def test_zwei_verschiedene_exporte_mit_gleicher_summe_bleiben_vorschlag(self):
        a, b = self.rechnung("A-1", "200.00"), self.rechnung("B-2", "200.00", self.api)
        self.sepa(a)
        self.sepa(b)
        self.einlesen(("", "SAMMLER", "-200,00"))
        u = self.umsatz()
        self.assertEqual(u.status, Bankumsatz.OFFEN)
        lauf = Zahlungslauf.objects.get(posten__rechnung=b)
        self.client.post(reverse("finanzen:bank_zuordnen", args=[u.pk]), {"lieferantenzahlung": f"lauf:{lauf.pk}"})
        a.refresh_from_db(), b.refresh_from_db()
        self.assertEqual((a.status, b.status), (RechnungStatus.EXPORTIERT, RechnungStatus.BEZAHLT))

    # ---- später erfasste Rechnung, Storno, Ignorieren ---------------------------------------------
    def test_rechnung_nach_der_abbuchung_erfasst_wird_beim_naechsten_import_gebucht(self):
        self.einlesen(("Kosatec", "RE-2026-4719", "-119,00"), ("KOSATEC COMPUTER GMBH", "Lastschrift Kd 24000", "-81,00"))
        self.assertEqual(Bankumsatz.objects.filter(status=Bankumsatz.IGNORIERT).count(), 2)
        a, b = self.rechnung("RE-2026-4719", "119.00"), self.rechnung("RE-2026-4720", "81.00")
        ergebnis = self.einlesen(("Kunde", "irgendein Eingang", "5,00"))
        a.refresh_from_db(), b.refresh_from_db()
        self.assertEqual((ergebnis["automatisch"], a.status, b.status), (1, RechnungStatus.BEZAHLT, RechnungStatus.OFFEN))
        self.assertEqual(self.umsatz(betrag=D("-81.00")).status, Bankumsatz.OFFEN)  # passt jetzt als Vorschlag: wieder offen

    def test_zahlungsstorno_gibt_die_abbuchung_frei_und_sie_wird_nicht_wieder_von_selbst_gebucht(self):
        r = self.rechnung("RE-2026-4721", "119.00")
        self.einlesen(("Kosatec", "RE-2026-4721", "-119,00"))
        r.refresh_from_db()
        r.zahlung_stornieren("falsche Rechnung", self.chef)
        u = self.umsatz()
        self.assertEqual((r.status, r.bankumsatz, u.status, u.ohne_automatik), (RechnungStatus.OFFEN, None, Bankumsatz.OFFEN, True))
        self.einlesen(("Kunde", "anderer Umsatz", "5,00"))
        self.assertEqual(bank.vorschlaege_nachbuchen(self.m, self.chef), 0)
        r.refresh_from_db()
        self.assertEqual(r.status, RechnungStatus.OFFEN)
        bank_lieferanten.rechnung_buchen(u, r, self.chef)  # von Hand geht es weiter
        r.refresh_from_db()
        self.assertEqual(r.status, RechnungStatus.BEZAHLT)

    def test_teilzahlungsstorno_gibt_die_abbuchung_frei(self):
        r = self.rechnung("RE-2026-4722", "119.00")
        self.einlesen(("Kosatec", "RE-2026-4722 Anzahlung", "-19,00"))
        u = self.umsatz()
        self.client.post(reverse("finanzen:bank_zuordnen", args=[u.pk]), {"lieferantenzahlung": f"re:{r.pk}"})
        u.refresh_from_db()
        self.assertEqual((u.status, r.teilgezahlt), (Bankumsatz.ZUGEORDNET, D("19.00")))
        einkauf.teilzahlung_stornieren(r.teilzahlungen.get(), "vertan", self.chef)
        u.refresh_from_db()
        self.assertEqual((u.status, u.ohne_automatik), (Bankumsatz.OFFEN, True))

    def test_von_hand_ignoriert_bleibt_ignoriert(self):
        r = self.rechnung("RE-2026-4723", "119.00")
        self.einlesen(("Kosatec", "RE-2026-4723", "-100,00"))
        u = self.umsatz()
        self.client.post(reverse("finanzen:bank_zuordnen", args=[u.pk]), {"aktion": "ignorieren"})
        Lieferantenrechnung.objects.filter(pk=r.pk).update(brutto=D("100.00"), netto=D("84.03"), steuer=D("15.97"))  # passt jetzt genau
        self.einlesen(("Kunde", "anderer Umsatz", "5,00"))
        u.refresh_from_db(), r.refresh_from_db()
        self.assertEqual((u.status, r.status), (Bankumsatz.IGNORIERT, RechnungStatus.OFFEN))

    def test_ein_umsatz_laesst_sich_nicht_zweimal_buchen(self):
        a, b = self.rechnung("RE-2026-4724", "119.00"), self.rechnung("RE-2026-4725", "119.00")
        self.einlesen(("Kosatec", "RE-2026-4724", "-119,00"))
        with self.assertRaisesMessage(ValueError, "bereits zugeordnet"):
            bank_lieferanten.rechnung_buchen(self.umsatz(), b, self.chef)
        b.refresh_from_db()
        self.assertEqual(b.status, RechnungStatus.OFFEN)
        with self.assertRaisesMessage(ValueError, "schon als bezahlt"):
            einkauf.rechnung_bezahlt_buchen(a, D("1"), HEUTE)

    def test_dieselbe_datei_zweimal_bucht_nicht_doppelt(self):
        self.rechnung("RE-2026-4726", "119.00")
        self.einlesen(("Kosatec", "RE-2026-4726", "-119,00"))
        ergebnis = self.einlesen(("Kosatec", "RE-2026-4726", "-119,00"))
        self.assertEqual((ergebnis["doppelt"], ergebnis["automatisch"], Bankumsatz.objects.count()), (1, 0, 1))

    # ---- Befunde der Prüfung vom 11.12.2026 -------------------------------------------------------
    def test_von_hand_gebuchte_anzahlung_wird_nicht_ein_zweites_mal_gezaehlt(self):
        r = self.rechnung("RE-2026-4730", "100.00")
        einkauf.teilzahlung_buchen(r, D("50.00"), HEUTE, self.chef)  # im Einkauf erfasst, ohne Abbuchung
        ergebnis = self.einlesen(("Kosatec", "RE-2026-4730 Anzahlung", "-50,00"))  # die Abbuchung derselben Anzahlung
        r.refresh_from_db()
        self.assertEqual((ergebnis["automatisch"], r.status, r.zahlbetrag()), (0, RechnungStatus.OFFEN, D("50.00")))
        self.assertEqual(self.umsatz().status, Bankumsatz.OFFEN)  # Vorschlag zur Prüfung
        self.assertEqual(bank.vorschlaege_nachbuchen(self.m, self.chef), 0)
        r.refresh_from_db()
        self.assertEqual(r.status, RechnungStatus.OFFEN)

    def test_skonto_lange_nach_der_frist_ist_nur_vorschlag_und_von_hand_teilzahlung(self):
        r = self.rechnung("RE-2026-4731", "1000.00", skonto_prozent=D("3"), skonto_bis=HEUTE - timedelta(days=30))
        self.einlesen(("Kosatec", "RE-2026-4731", "-970,00"))
        u = self.umsatz()
        r.refresh_from_db()
        self.assertEqual((r.status, u.status), (RechnungStatus.OFFEN, Bankumsatz.OFFEN))
        bank_lieferanten.rechnung_buchen(u, r, self.chef)
        r.refresh_from_db()
        self.assertEqual((r.status, r.teilgezahlt, r.zahlbetrag()), (RechnungStatus.OFFEN, D("970.00"), D("30.00")))

    def test_nummernsuche_trifft_nicht_in_datum_iban_oder_nummer_mit_zusatz(self):
        im_text = bank_lieferanten.nummer_im_text
        self.assertFalse(im_text("1001", "Abo vom 10.01.2026"))
        self.assertFalse(im_text("34567890", "IBAN DE12 3456 7890 1234 5678 90 Miete"))
        self.assertFalse(im_text("123456", "RE 123456-7"))
        self.assertFalse(im_text("123456", "RE 123456/2"))
        self.assertFalse(im_text("123456", "Vertrag 9-123456"))
        self.assertFalse(im_text("47110815", "Kd-Nr. 4711, 0815"))
        self.assertTrue(im_text("123456", "RE 123456."))
        self.assertTrue(im_text("123456", "Rechnung 123 456 vom 01.12."))  # Zeilenumbruch des Auszugs
        self.assertTrue(im_text("RE-2026/4711", "SVWZ+RE 2026-4711"))
        self.assertTrue(im_text("INV 4711 B", "inv4711b"))

    def test_kurze_zahl_als_nummer_bucht_nur_mit_passendem_empfaenger(self):
        a = self.rechnung("2026", "29.99")
        self.einlesen(("Streamingdienst", "Abo Dezember 2026", "-29,99"))
        a.refresh_from_db()
        self.assertEqual((a.status, self.umsatz().status), (RechnungStatus.OFFEN, Bankumsatz.OFFEN))  # nur Vorschlag
        Bankumsatz.objects.all().delete()
        self.einlesen(("Kosatec Computer GmbH", "Rechnung 2026", "-29,99"))
        a.refresh_from_db()
        self.assertEqual(a.status, RechnungStatus.BEZAHLT)

    def test_sepa_export_gilt_nur_einmal_und_nur_solange_alles_exportiert_ist(self):
        r = self.rechnung("A-1000", "200.00")
        self.sepa(r, teil={r: "50,00"})
        lauf = Zahlungslauf.objects.get()
        self.einlesen(("Kosatec", "RE A-1000", "-50,00"))  # über die Rechnungsnummer als Teilzahlung gebucht
        r.refresh_from_db()
        self.assertEqual(r.teilgezahlt, D("50.00"))
        self.einlesen(("", "zweite Abbuchung", "-50,00"), tag=HEUTE - timedelta(days=1))
        zweite = self.umsatz(zweck="zweite Abbuchung")
        Bankumsatz.objects.filter(pk=zweite.pk).update(status=Bankumsatz.OFFEN)
        with self.assertRaisesMessage(ValueError, "inzwischen anders gebucht"):
            bank_lieferanten.lauf_buchen(zweite, lauf, self.chef)  # veraltete Seite schickt den alten Export
        r.refresh_from_db()
        self.assertEqual(r.teilgezahlt, D("50.00"))

    def test_freigegebene_abbuchung_wird_beim_erneuten_pruefen_nicht_ignoriert(self):
        r = self.rechnung("RE-2026-4732", "119.00")
        self.einlesen(("Kosatec", "RE-2026-4732", "-119,00"))
        r.refresh_from_db()
        r.zahlung_stornieren("vertan", self.chef)
        self.assertIn("Abbuchung vom", r.historie)
        u = self.umsatz()
        self.assertFalse(bank.zuordnen_automatisch(u, self.chef))
        u.refresh_from_db()
        self.assertEqual(u.status, Bankumsatz.OFFEN)
