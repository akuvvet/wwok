"""Automatischer Bankauszug-Upload vom Büro-PC: Schlüssel je Mandant, Mandantentrennung, Import wie von Hand."""
import os
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde, Zahlungsbedingung
from apps.verkauf.models import Beleg, Belegart, Position

from . import bank_upload, services
from .models import Bankumsatz

KOPF = "Buchungstag;Name;IBAN;Verwendungszweck;Betrag\n"
OKAY, ZONE = "o" * 40, "z" * 40
CAMT = (b'<?xml version="1.0"?><Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt><Stmt><Ntry>'
        b'<Amt Ccy="EUR">50.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><BookgDt><Dt>2026-12-01</Dt></BookgDt>'
        b'<NtryDtls><TxDtls><RmtInf><Ustrd>Danke</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry></Stmt></BkToCstmrStmt></Document>')


@override_settings(SECURE_SSL_REDIRECT=False)
@mock.patch.dict(os.environ, {"BANK_UPLOAD_SCHLUESSEL_OKAY": OKAY, "BANK_UPLOAD_SCHLUESSEL_ZONE": ZONE})
@mock.patch.object(bank_upload, "heute", new=lambda: date(2026, 12, 8))  # die Testdateien buchen am 01.12.2026
class BankUploadTest(TestCase):
    def setUp(self):
        self.okay = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")

    def senden(self, inhalt, mandant="OKAY", schluessel=OKAY, **extra):
        kopf = {"HTTP_AUTHORIZATION": f"Bearer {schluessel}"} if schluessel is not None else {}
        return self.client.post(reverse("finanzen:bank_upload", args=[mandant]), data=inhalt,
                                content_type="application/octet-stream", **kopf, **extra)

    def csv(self, zweck="Danke", betrag="50,00"):
        return (KOPF + f"01.12.2026;Kunde GmbH;DE02;{zweck};{betrag}\n").encode("cp1252")

    def test_csv_wird_eingelesen_ohne_anmeldung_und_ohne_csrf(self):
        from django.test import Client
        fremd = Client(enforce_csrf_checks=True)
        antwort = fremd.post(reverse("finanzen:bank_upload", args=["OKAY"]), data=self.csv(),
                             content_type="application/octet-stream", HTTP_AUTHORIZATION=f"Bearer {OKAY}")
        self.assertEqual(antwort.status_code, 200)
        self.assertEqual(antwort.json(), {"gelesen": 1, "neu": 1, "doppelt": 0, "automatisch": 0})
        u = Bankumsatz.objects.get()
        self.assertEqual((u.mandant, u.betrag, u.importiert_von), (self.okay, Decimal("50.00"), None))

    def test_dieselbe_datei_zweimal_legt_nichts_doppelt_an(self):
        self.senden(self.csv())
        antwort = self.senden(self.csv())
        self.assertEqual((antwort.json()["neu"], antwort.json()["doppelt"]), (0, 1))
        self.assertEqual(Bankumsatz.objects.count(), 1)

    def test_camt_wird_am_inhalt_erkannt(self):
        antwort = self.senden(CAMT)
        self.assertEqual(antwort.status_code, 200)
        self.assertEqual(Bankumsatz.objects.get().zweck, "Danke")

    def test_rechnungsnummer_wird_gebucht_wie_beim_import_von_hand(self):
        kunde = Kunde.objects.create(nummer="1", name1="Kunde GmbH")
        zb = Zahlungsbedingung.objects.create(bezeichnung="10 Tage x", tage_netto=10)
        rechnung = Beleg.objects.create(mandant=self.okay, art=Belegart.RECHNUNG, kunde=kunde, zahlungsbedingung=zb)
        Position.objects.create(beleg=rechnung, bezeichnung="Dienst", einzelpreis=Decimal("100"))
        rechnung.abschliessen()
        rechnung.refresh_from_db()
        antwort = self.senden(self.csv(rechnung.nummer, "119,00"))
        self.assertEqual(antwort.json()["automatisch"], 1)
        self.assertEqual(services.offen(rechnung), Decimal("0.00"))

    def test_falscher_fehlender_und_fremder_schluessel_werden_abgelehnt(self):
        for schluessel in ("x" * 40, "", None, ZONE):  # ZONE: Schlüssel des anderen Mandanten gilt nicht für OKAY
            antwort = self.senden(self.csv(), schluessel=schluessel)
            self.assertEqual(antwort.status_code, 403, schluessel)
        self.assertEqual(self.senden(self.csv(), mandant="GIBTSNICHT").status_code, 403)
        self.assertFalse(Bankumsatz.objects.exists())

    def test_jeder_schluessel_bucht_nur_in_seinen_mandanten(self):
        self.senden(self.csv(), mandant="zone", schluessel=ZONE)  # Kurzname ohne Rücksicht auf Groß-/Kleinschreibung
        self.assertEqual(Bankumsatz.objects.get().mandant, self.zone)

    def test_ohne_oder_mit_zu_kurzem_schluessel_in_der_env_ist_die_schnittstelle_aus(self):
        with mock.patch.dict(os.environ, {"BANK_UPLOAD_SCHLUESSEL_OKAY": "kurz"}):
            self.assertEqual(self.senden(self.csv(), schluessel="kurz").status_code, 403)
            self.assertFalse(bank_upload.eingerichtet(self.okay))
        with mock.patch.dict(os.environ, {"BANK_UPLOAD_SCHLUESSEL_OKAY": ""}):
            self.assertEqual(self.senden(self.csv(), schluessel="").status_code, 403)
        self.assertFalse(Bankumsatz.objects.exists())

    def test_inaktiver_mandant_wird_abgelehnt(self):
        Mandant.objects.filter(pk=self.okay.pk).update(aktiv=False)
        self.assertEqual(self.senden(self.csv()).status_code, 403)

    def test_unlesbare_und_leere_datei_melden_422_und_legen_nichts_an(self):
        antwort = self.senden(b"das ist kein Kontoauszug")
        self.assertEqual(antwort.status_code, 422)
        self.assertIn("Kopfzeile", antwort.json()["fehler"])
        self.assertEqual(self.senden(b"  \n").status_code, 422)
        halb = (KOPF + "01.12.2026;A;DE02;gut;10,00\n01.12.2026;B;DE02;kaputt;zehn\n").encode()
        self.assertEqual(self.senden(halb).status_code, 422)
        self.assertFalse(Bankumsatz.objects.exists())  # alles oder nichts

    def test_zu_grosse_datei_wird_abgelehnt(self):
        self.assertEqual(self.senden(b"x" * (bank_upload.GROESSE_MAX + 1)).status_code, 413)

    def test_grosse_datei_ueber_2_5_mb_wird_angenommen_nur_letzte_90_tage(self):
        # Entscheidung des Nutzers 08.12.2026: ganzer Verlauf seit 2008 (6,4 MB) – angenommen, übernommen nur die letzten 90 Tage
        alt = "".join(f"15.03.2010;Altkunde {i};DE02;Zweck {i} {'x' * 200};{i},00\n" for i in range(1, 12001))
        inhalt = (KOPF + alt + "01.12.2026;Kunde GmbH;DE02;Neu;50,00\n10.09.2026;Kunde GmbH;DE02;Grenze;20,00\n").encode("cp1252")
        self.assertGreater(len(inhalt), 2.5 * 1024 * 1024)  # über DATA_UPLOAD_MAX_MEMORY_SIZE
        antwort = self.senden(inhalt)
        self.assertEqual(antwort.status_code, 200)
        self.assertEqual(antwort.json(), {"gelesen": 12002, "neu": 2, "doppelt": 0, "automatisch": 0, "zu_alt": 12000})
        self.assertEqual(sorted(Bankumsatz.objects.values_list("zweck", flat=True)), ["Grenze", "Neu"])

    def test_nur_post(self):
        self.assertEqual(self.client.get(reverse("finanzen:bank_upload", args=["OKAY"])).status_code, 405)

    def test_bankseite_zeigt_stand_des_automatischen_imports(self):
        self.client.force_login(get_user_model().objects.create_superuser("t", "t@example.test", "x" * 14))
        s = self.client.session
        s["mandant_id"] = self.okay.pk
        s.save()
        seite = self.client.get(reverse("finanzen:bank"))
        self.assertContains(seite, "zuletzt neue Umsätze: noch keiner")
        self.assertContains(seite, "/finanzen/bank/upload/OKAY/")
        self.assertNotContains(seite, OKAY)  # der Schlüssel erscheint nie in der Oberfläche
        self.senden(self.csv())
        self.assertNotContains(self.client.get(reverse("finanzen:bank")), "noch keiner")
        with mock.patch.dict(os.environ, {"BANK_UPLOAD_SCHLUESSEL_OKAY": ""}):
            self.assertContains(self.client.get(reverse("finanzen:bank")), "nicht eingerichtet")

    def test_fremde_kodierung_ueberlanges_feld_und_riesenbetrag_melden_422_statt_absturz(self):
        fremd = b'<?xml version="1.0" encoding="shift_jis"?><Document><Ntry/></Document>'
        lang = (KOPF + "01.12.2026;A;DE02;" + "x" * 140000 + ";10,00\n").encode()
        riesig = (KOPF + "01.12.2026;A;DE02;zu viel;99999999999,00\n").encode()
        for inhalt in (fremd, lang, riesig):
            self.assertEqual(self.senden(inhalt).status_code, 422, inhalt[:40])
        self.assertFalse(Bankumsatz.objects.exists())

    def test_starmoney_spalten_name_wird_erkannt_eigene_iban_nicht_als_zahler_gespeichert(self):
        Mandant.objects.filter(pk=self.okay.pk).update(iban="DE02 1203 0000 0000 2020 51")
        kopf = ('"IBAN";"Betrag";"Buchungstag";"Begünstigter/Absender - Name";"Verwendungszweckzeile 1";'
                '"Verwendungszweckzeile 2";"Verwendungszweckzeile 3";"Verwendungszweckzeile 4"\n')
        zeile = '"DE02120300000000202051";"-12,50";"7.12.2026";"Kunde GmbH";"Rechnung";"Nr. 4711";"";""\n'
        self.assertEqual(self.senden((kopf + zeile).encode("cp1252")).status_code, 200)
        u = Bankumsatz.objects.get()
        self.assertEqual((u.name, u.iban, u.zweck, u.betrag, u.buchungsdatum.isoformat()),
                         ("Kunde GmbH", "", "Rechnung Nr. 4711", Decimal("-12.50"), "2026-12-07"))

    def test_iban_der_gegenseite_hat_vorrang_und_bleibt_erhalten(self):
        Mandant.objects.filter(pk=self.okay.pk).update(iban="DE02120300000000202051")
        kopf = "IBAN;Betrag;Buchungstag;Begünstigter/Absender - Name;Begünstigter/Absender - IBAN;Verwendungszweckzeile 1\n"
        self.senden((kopf + "DE02120300000000202051;10,00;07.12.2026;Kunde GmbH;DE89370400440532013000;Danke\n").encode("cp1252"))
        self.assertEqual(Bankumsatz.objects.get().iban, "DE89370400440532013000")

    def test_jedes_bankkonto_des_mandanten_gilt_als_eigenes_konto(self):
        from apps.kern.models import Zahlungskonto
        Mandant.objects.filter(pk=self.okay.pk).update(iban="DE02120300000000202051")
        Zahlungskonto.objects.create(mandant=self.okay, art="bank", bezeichnung="Postbank", iban="DE89370400440532013000")
        Zahlungskonto.objects.create(mandant=self.zone, art="bank", bezeichnung="ZONE-Konto", iban="DE75512108001245126199")
        kopf = "IBAN;Betrag;Buchungstag;Begünstigter/Absender - Name;Verwendungszweckzeile 1\n"
        zeilen = ("DE89 3704 0044 0532 0130 00;10,00;07.12.2026;Kunde A;zweites eigenes Konto\n"
                  "DE02120300000000202051;20,00;07.12.2026;Kunde B;erstes eigenes Konto\n")
        self.assertEqual(self.senden((kopf + zeilen).encode("cp1252")).status_code, 200)
        self.assertEqual(dict(Bankumsatz.objects.values_list("name", "iban")), {"Kunde A": "", "Kunde B": ""})

    # ---- Konto der Datei muss zum Mandanten gehören (11.12.2026: ZONE-Auszüge landeten bei OKAY) ----
    STARMONEY = "IBAN;Betrag;Buchungstag;Begünstigter/Absender - Name;Verwendungszweckzeile 1\n"

    def konten(self):
        from apps.kern.models import Zahlungskonto
        Mandant.objects.filter(pk=self.okay.pk).update(iban="DE02120300000000202051")
        Zahlungskonto.objects.create(mandant=self.zone, art="bank", bezeichnung="ZONE-Konto", iban="DE75 5121 0800 1245 1261 99")

    def zone_datei(self, *zeilen):
        zeilen = zeilen or ("-130,00;07.12.2026;Finanzamt;Rate", "296,31;07.12.2026;Kunde B;Danke")
        return (self.STARMONEY + "".join(f"DE75512108001245126199;{z}\n" for z in zeilen)).encode("cp1252")

    def test_auszug_der_anderen_firma_wird_abgelehnt_und_bleibt_fuer_sie_liegen(self):
        self.konten()
        antwort = self.senden(self.zone_datei())
        self.assertEqual(antwort.status_code, 409)
        self.assertIn("6199", antwort.json()["fehler"])
        self.assertFalse(Bankumsatz.objects.exists())
        self.assertEqual(self.senden(self.zone_datei(), "ZONE", ZONE).json()["neu"], 2)
        self.assertEqual(set(Bankumsatz.objects.values_list("mandant__kurzname", "iban")), {("ZONE", "")})

    def test_konto_das_nirgends_eingetragen_ist_wird_abgelehnt(self):
        self.konten()
        datei = (self.STARMONEY + "DE44500105175407324931;10,00;07.12.2026;Kunde;Danke\n").encode("cp1252")
        self.assertEqual(self.senden(datei).status_code, 409)
        self.assertFalse(Bankumsatz.objects.exists())

    def test_datei_ohne_eigenes_konto_wird_wie_bisher_angenommen(self):
        self.konten()  # Spalte IBAN ohne Spalte der Gegenseite: IBAN des Zahlers, auch wenn es ein Konto der anderen Firma ist
        datei = (KOPF + "01.12.2026;ZONE Handel;DE75512108001245126199;Umbuchung;50,00\n").encode("cp1252")
        self.assertEqual(self.senden(datei).status_code, 200)
        self.assertEqual(Bankumsatz.objects.get().iban, "DE75512108001245126199")

    def test_camt_mit_fremdem_konto_wird_abgelehnt(self):
        self.konten()
        fremd = CAMT.replace(b"<Stmt>", b"<Stmt><Acct><Id><IBAN>DE75512108001245126199</IBAN></Id></Acct>")
        self.assertEqual(self.senden(fremd).status_code, 409)
        self.assertEqual(self.senden(fremd, "ZONE", ZONE).status_code, 200)
        eigen = CAMT.replace(b"<Stmt>", b"<Stmt><Acct><Id><IBAN>DE02120300000000202051</IBAN></Id></Acct>")
        self.assertEqual(self.senden(eigen).status_code, 200)

    def test_import_von_hand_meldet_fremdes_konto(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        self.konten()
        chef = get_user_model().objects.create_superuser("chef", password="x")
        self.client.force_login(chef)
        sitzung = self.client.session
        sitzung["mandant_id"] = self.okay.pk
        sitzung.save()
        antwort = self.client.post(reverse("finanzen:bank"), {"datei": SimpleUploadedFile("a.csv", self.zone_datei())}, follow=True)
        self.assertContains(antwort, "nicht eingetragen")
        self.assertFalse(Bankumsatz.objects.exists())

    def test_falsch_eingelesene_umsaetze_ziehen_zum_richtigen_mandanten_um(self):
        from io import StringIO
        from django.core.management import call_command
        from . import bank
        # so war es vor der Prüfung: ZONE-Datei bei OKAY eingelesen, das eigene Konto als IBAN des Zahlers gespeichert
        Mandant.objects.filter(pk=self.okay.pk).update(iban="DE02120300000000202051")
        for name, betrag, zweck in (("Finanzamt", "-130.00", "Rate"), ("Kunde B", "296.31", "Danke"), ("Kunde B", "296.31", "Danke"),
                                    ("Kunde C", "5.00", "schon bei ZONE"), ("Kunde D", "7.00", "zugeordnet")):
            Bankumsatz.objects.create(mandant=self.okay, buchungsdatum=date(2026, 12, 7), betrag=Decimal(betrag), name=name,
                                      iban="DE75512108001245126199", zweck=zweck, pruefsumme=f"{name}{zweck}{Bankumsatz.objects.count()}",
                                      status=Bankumsatz.IGNORIERT if betrag.startswith("-") else Bankumsatz.OFFEN)
        Bankumsatz.objects.filter(name="Kunde D").update(status=Bankumsatz.ZUGEORDNET)
        echt = Bankumsatz.objects.create(mandant=self.okay, buchungsdatum=date(2026, 12, 7), betrag=Decimal("9.00"), name="echter Kunde",
                                         iban="DE89370400440532013000", zweck="bleibt", pruefsumme="echt")
        self.konten()
        self.senden(self.zone_datei("5,00;07.12.2026;Kunde C;schon bei ZONE"), "ZONE", ZONE)
        aus = StringIO()
        call_command("bankumsatz_umziehen", von="OKAY", nach="ZONE", ab=date(2099, 1, 1), stdout=aus)
        self.assertIn("0 Umsätze", aus.getvalue())  # --ab: nur ab diesem Tag eingelesene
        aus = StringIO()
        call_command("bankumsatz_umziehen", von="OKAY", nach="ZONE", ab=date(2020, 1, 1), stdout=aus)  # nur zählen
        self.assertIn("5 Umsätze", aus.getvalue())
        self.assertEqual(Bankumsatz.objects.filter(mandant=self.okay).count(), 6)
        call_command("bankumsatz_umziehen", von="OKAY", nach="ZONE", ausfuehren=True, stdout=aus)
        self.assertEqual(set(Bankumsatz.objects.filter(mandant=self.okay).values_list("name", flat=True)), {"Kunde D", "echter Kunde"})
        zone = Bankumsatz.objects.filter(mandant=self.zone)
        self.assertEqual(sorted(zone.values_list("name", "iban")), [("Finanzamt", ""), ("Kunde B", ""), ("Kunde B", ""), ("Kunde C", "")])
        self.assertEqual(zone.get(name="Finanzamt").status, Bankumsatz.IGNORIERT)  # wie bei einem frischen Import
        # derselbe Auszug kommt später noch einmal für ZONE: nichts doppelt
        ergebnis = self.senden(self.zone_datei("-130,00;07.12.2026;Finanzamt;Rate", "296,31;07.12.2026;Kunde B;Danke",
                                               "296,31;07.12.2026;Kunde B;Danke"), "ZONE", ZONE).json()
        self.assertEqual((ergebnis["neu"], ergebnis["doppelt"]), (0, 3))
        self.assertEqual(bank.umziehen(self.okay, self.zone, ausfuehren=True)["umgezogen"], 0)
        echt.refresh_from_db()
        self.assertEqual(echt.mandant, self.okay)
