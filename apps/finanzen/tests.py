from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde, Zahlungsbedingung
from apps.verkauf.models import Beleg, Belegart, Position

from . import services
from .models import Bankumsatz, Kassenbuch, Mahnung, Zahlung

from .pdf import mahnung_pdf
from apps.kern.testhilfe import mit_logo


@override_settings(SECURE_SSL_REDIRECT=False)
class FinanzenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.kunde = Kunde.objects.create(nummer="1", name1="Kunde GmbH", email="k@example.test")
        self.zb = Zahlungsbedingung.objects.create(bezeichnung="10 Tage", tage_netto=10, tage_mahnung=11,
                                                   druck_text="Zahlbar bis ff.ff.ffff")

    def rechnung(self, tage_alt=0, netto="100"):
        b = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.kunde, zahlungsbedingung=self.zb,
                                 belegdatum=date.today() - timedelta(days=tage_alt))
        Position.objects.create(beleg=b, bezeichnung="Dienst", einzelpreis=Decimal(netto))
        b.abschliessen()
        Beleg.objects.filter(pk=b.pk).update(belegdatum=date.today() - timedelta(days=tage_alt))  # der Abschluss setzt das Tagesdatum: Alter danach einstellen
        b.refresh_from_db()
        return b

    def test_offen_zahlung_teilzahlung_gutschrift(self):
        b = self.rechnung()
        self.assertEqual(services.offen(b), Decimal("119.00"))
        services.zahlung_buchen(b, Decimal("19"), date.today(), "ue")
        self.assertEqual(services.offen(b), Decimal("100.00"))
        g = b.gutschrift_erzeugen()
        self.assertEqual(services.offen(b), Decimal("100.00"))  # Entwurf zählt nicht
        g.abschliessen()
        self.assertEqual(services.offen(b), Decimal("100.00"))  # die Gutschrift allein mindert die Rechnung nicht
        services.gutschrift_verrechnen(g, b, Decimal("119.00"))
        self.assertEqual(services.offen(b), Decimal("-19.00"))  # Gutschrift über alles: 19 € zu viel gezahlt
        self.assertEqual(len(services.offene_rechnungen(self.m)), 1)

    def test_offene_rechnungen_ergebnis_wie_einzelberechnung(self):
        """Vergleichstest: die schnelle Abfrage liefert dieselben Werte wie offen()/bezahlt()/gutgeschrieben() je Beleg."""
        a = self.rechnung(tage_alt=30)
        b = self.rechnung(tage_alt=20, netto="50")
        c = self.rechnung(tage_alt=10, netto="10")
        d = self.rechnung(tage_alt=3)
        services.zahlung_buchen(a, Decimal("19"), date.today(), "ue")
        services.zahlung_buchen(b, Decimal("59.50"), date.today(), "ue")  # voll bezahlt -> nicht offen
        g = c.gutschrift_erzeugen()
        g.abschliessen()
        services.gutschrift_verrechnen(g, c, Decimal("5"))
        services.mahnung_erstellen(a, 1)
        zeilen = services.offene_rechnungen(self.m)
        self.assertEqual([z["beleg"] for z in zeilen], [a, c, d])
        for z in zeilen:
            beleg = z["beleg"]
            self.assertEqual(z["offen"], services.offen(beleg))
            self.assertEqual(z["bezahlt"], services.bezahlt(beleg))
            self.assertEqual(z["gutschrift"], services.gutgeschrieben(beleg))
        self.assertEqual([z["mahnstufe"] for z in zeilen], [1, 0, 0])

    def test_startseite_abfragen_unabhaengig_von_rechnungsanzahl(self):
        services.stufen(self.m)  # Standardstufen vorab anlegen

        def abfragen():
            from django.db import connection
            from django.test.utils import CaptureQueriesContext
            with CaptureQueriesContext(connection) as ctx:
                services.mahnvorschlag(self.m)
            return len(ctx)

        self.rechnung(tage_alt=30)
        wenige = abfragen()
        for i in range(4):
            r = self.rechnung(tage_alt=40 + i)
            services.zahlung_buchen(r, Decimal("10"), date.today(), "ue")
            services.mahnung_erstellen(r, 1)
        self.assertEqual(abfragen(), wenige)

    def test_zahlung_unveraenderlich_und_nur_auf_abgeschlossene_rechnung(self):
        b = self.rechnung()
        z = services.zahlung_buchen(b, Decimal("10"), date.today(), "ba")
        with self.assertRaises(PermissionError):
            z.delete()
        offen = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.kunde)
        with self.assertRaises(ValueError):
            services.zahlung_buchen(offen, Decimal("1"), date.today(), "ba")

    def test_mahnvorschlag_und_stufen(self):
        neu = self.rechnung(tage_alt=5)
        alt = self.rechnung(tage_alt=30)
        v = services.mahnvorschlag(self.m)
        self.assertEqual([z["beleg"] for z in v], [alt])  # die neue ist noch nicht mahnfällig
        self.assertEqual(v[0]["stufe"].stufe, 1)
        mahnung = services.mahnung_erstellen(alt, 1)
        self.assertEqual(mahnung.frist, date.today() + timedelta(days=7))
        self.assertEqual(services.mahnvorschlag(self.m), [])  # Stufe 2 erst nach 7 Tagen
        spaeter = date.today() + timedelta(days=8)
        v = services.mahnvorschlag(self.m, spaeter)
        self.assertEqual((v[0]["stufe"].stufe, v[0]["stufe"].gebuehr), (2, Decimal("5.00")))
        with self.assertRaises(Exception):
            services.mahnung_erstellen(alt, 1)  # Stufe nur einmal
        services.zahlung_buchen(alt, Decimal("119"), date.today(), "ue")
        self.assertEqual([z["beleg"] for z in services.mahnvorschlag(self.m, spaeter)], [neu])  # bezahlt -> keine Mahnung
        self.assertTrue(mahnung_pdf(mahnung).startswith(b"%PDF"))
        ohne = mahnung_pdf(mahnung)
        with mit_logo(self.m):
            self.assertGreater(len(mahnung_pdf(type(mahnung).objects.get(pk=mahnung.pk))), len(ohne))  # Logo eingebettet
        self.assertIn("Rechnung " + alt.nummer, mahnung_text(mahnung))

    def test_kontoauszug_und_kreditlimit(self):
        b = self.rechnung()
        services.zahlung_buchen(b, Decimal("50"), date.today(), "ue")
        zeilen, saldo = services.kontoauszug(self.m, self.kunde)
        self.assertEqual((len(zeilen), saldo), (2, Decimal("69.00")))
        self.assertEqual(services.kunde_offen(self.m, self.kunde), Decimal("69.00"))

    def test_kreditwarnung_steht_neben_dem_limit(self):
        from apps.stammdaten.models import KundeMandant
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        md = KundeMandant.objects.create(kunde=self.kunde, mandant=self.m, kreditlimit=Decimal("100"))
        self.rechnung()
        html = self.client.get(reverse("verkauf:kunde", args=[self.kunde.pk])).content.decode()
        self.assertNotIn('class="warnung">Kreditlimit', html)
        self.assertLess(html.index("Kreditlimit:"), html.index("−19,"))  # offen 119 − Limit 100
        self.assertLess(html.index("−19,"), html.index("Offene Posten:", html.index("<main")))  # Seitenleiste nicht mitzählen
        self.assertIn("offen 119,", html)
        self.assertNotIn("Überschritten", html)
        md.kreditlimit = Decimal("500")
        md.save()
        self.assertNotContains(self.client.get(reverse("verkauf:kunde", args=[self.kunde.pk])), "🔴")

    def test_masken(self):
        user = get_user_model().objects.create_user("t", password="x" * 14)
        self.client.force_login(user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        b = self.rechnung(tage_alt=30)
        self.assertContains(self.client.get(reverse("finanzen:offene_posten")), b.nummer)
        self.client.post(reverse("finanzen:zahlung", args=[b.pk]), {"betrag": "19,00", "datum": date.today().isoformat(), "zahlart": "ue"})
        self.assertEqual(Zahlung.objects.get().betrag, Decimal("19.00"))
        self.assertContains(self.client.get(reverse("finanzen:mahnwesen")), b.nummer)
        self.client.post(reverse("finanzen:mahnungen_erstellen"), {"auswahl": f"{b.pk}:1"})
        m = Mahnung.objects.get()
        self.assertEqual(self.client.get(reverse("finanzen:mahnung_pdf", args=[m.pk]))["Content-Type"], "application/pdf")
        self.assertContains(self.client.get(reverse("finanzen:kontoauszug", args=[self.kunde.pk])), "Saldo")
        self.assertContains(self.client.get(reverse("finanzen:kontoauszug", args=[self.kunde.pk])), "?format=pdf")
        pdf = self.client.get(reverse("finanzen:kontoauszug", args=[self.kunde.pk]), {"format": "pdf"})
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        import io

        from pypdf import PdfReader
        text = "\n".join(s.extract_text() or "" for s in PdfReader(io.BytesIO(pdf.content)).pages)
        self.assertIn("Kundenkontoauszug", text)
        self.assertIn(f"Rechnung {b.nummer}", text)
        self.assertContains(self.client.get(reverse("verkauf:kunde", args=[self.kunde.pk])), "Offene Posten")
        self.assertContains(self.client.get(reverse("verkauf:beleg", args=[b.pk])), 'aria-label="Zahlungen"')
        self.assertContains(self.client.get(reverse("finanzen:mahnung_mail", args=[m.pk])), "Zahlungserinnerung")


from .mahntext import text_fuer as mahnung_text  # noqa: E402


@override_settings(SECURE_SSL_REDIRECT=False)
class BuchhaltungTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", datev_berater="12345", datev_mandant="1")
        self.kunde = Kunde.objects.create(nummer="10072", name1="Kunde GmbH")
        self.zb = Zahlungsbedingung.objects.create(bezeichnung="10 Tage", tage_netto=10, tage_mahnung=11)

    def rechnung(self, netto="100"):
        b = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.kunde, zahlungsbedingung=self.zb)
        Position.objects.create(beleg=b, bezeichnung="Dienst", einzelpreis=Decimal(netto))
        b.abschliessen()
        b.refresh_from_db()
        return b

    def test_csv_import_automatische_zuordnung_und_dubletten(self):
        from . import bank
        a, b = self.rechnung(), self.rechnung("200")
        csv_text = (
            "Kontostand;123\n\nBuchungstag;Valuta;Name Zahlungsbeteiligter;IBAN Zahlungsbeteiligter;Verwendungszweck;Betrag\n"
            f"24.10.2026;24.10.2026;Kunde GmbH;DE02120300000000202051;Rechnung {a.nummer} danke;119,00\n"
            f"24.10.2026;24.10.2026;Kunde GmbH;DE02120300000000202051;Zahlung {b.nummer};100,00\n"
            "24.10.2026;24.10.2026;Miete;DE00;Miete Oktober;-1.500,00\n"
            "24.10.2026;24.10.2026;Unbekannt;DE11;ohne Bezug;50,00\n")
        erg = bank.importiere(self.m, "auszug.csv", csv_text.encode("cp1252"))
        self.assertEqual(erg, {"gelesen": 4, "neu": 4, "doppelt": 0, "automatisch": 2})
        self.assertEqual(services.offen(a), Decimal("0.00"))
        self.assertEqual(services.offen(b), Decimal("138.00"))  # Teilzahlung wird gebucht (früher nur Vorschlag)
        teil = Bankumsatz.objects.get(betrag=Decimal("100.00"))
        self.assertEqual((teil.status, teil.vorschlag), ("zugeordnet", b))
        self.assertEqual(Bankumsatz.objects.get(betrag=Decimal("-1500.00")).status, "ignoriert")
        self.assertEqual(bank.importiere(self.m, "auszug.csv", csv_text.encode("cp1252"))["doppelt"], 4)
        with self.assertRaises(ValueError):
            bank.zuordnen(teil, b)

    def test_csv_verwendungszweckzeilen_statt_buchungstext(self):
        from . import bank
        a = self.rechnung()
        csv_text = (
            "Buchungstag;Buchungstext;Name Zahlungsbeteiligter;IBAN Zahlungsbeteiligter;Verwendungszweckzeile 1;"
            "Verwendungszweckzeile 2;Betrag\n"
            f"24.10.2026;SEPA-CT HABEN EINZELBUCHUNG;Kunde GmbH;DE02;Rechnung {a.nummer};Kd 4711;119,00\n"
            "24.10.2026;SEPA-CT HABEN EINZELBUCHUNG;Ohne Zweck;DE03;;;20,00\n")
        u = bank.lese_csv(csv_text.encode("cp1252"))
        self.assertEqual(u[0]["zweck"], f"Rechnung {a.nummer} Kd 4711")
        self.assertEqual(u[1]["zweck"], "SEPA-CT HABEN EINZELBUCHUNG")  # ohne Verwendungszweck bleibt der Buchungstext
        erg = bank.importiere(self.m, "auszug.csv", csv_text.encode("cp1252"))
        self.assertEqual((erg["neu"], erg["automatisch"]), (2, 1))
        self.assertEqual(services.offen(a), Decimal("0.00"))

    def test_csv_erneuter_import_ergaenzt_zweck_ohne_dubletten(self):
        """Bis 0.61.11 stand bei „Verwendungszweckzeile 1“ nur der Buchungstext im Zweck; erneuter Import korrigiert offene Zeilen."""
        from . import bank
        a = self.rechnung()
        csv_text = (
            "Buchungstag;Buchungstext;Name Zahlungsbeteiligter;IBAN Zahlungsbeteiligter;Verwendungszweckzeile 1;Betrag\n"
            f"24.10.2026;SEPA-CT HABEN EINZELBUCHUNG;Kunde GmbH;DE02;{a.nummer};119,00\n"
            "24.10.2026;SEPA-CT HABEN EINZELBUCHUNG;Kunde GmbH;DE02;ohne Bezug;5,00\n")
        for u in bank.lese_csv(csv_text.encode()):  # Altbestand wie früher eingelesen
            Bankumsatz.objects.create(mandant=self.m, buchungsdatum=u["datum"], betrag=u["betrag"], name=u["name"],
                                      iban=u["iban"], zweck=u["zweck_bisher"],
                                      pruefsumme=bank.pruefsumme(self.m, {**u, "zweck": u["zweck_bisher"]}))
        Bankumsatz.objects.filter(betrag=Decimal("5.00")).update(status=Bankumsatz.IGNORIERT)
        erg = bank.importiere(self.m, "auszug.csv", csv_text.encode())
        self.assertEqual((erg["neu"], erg["doppelt"], erg["ergaenzt"], erg["automatisch"]), (0, 2, 1, 1))
        self.assertEqual(Bankumsatz.objects.count(), 2)
        self.assertEqual(Bankumsatz.objects.get(betrag=Decimal("119.00")).zweck, a.nummer)
        self.assertEqual(Bankumsatz.objects.get(betrag=Decimal("5.00")).zweck, "SEPA-CT HABEN EINZELBUCHUNG")  # erledigte bleiben
        self.assertEqual(services.offen(a), Decimal("0.00"))
        self.assertEqual(bank.importiere(self.m, "auszug.csv", csv_text.encode())["doppelt"], 2)

    def test_camt_import(self):
        from . import bank
        a = self.rechnung()
        xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Document xmlns="urn:iso:std:iso:20022:tech:xsd:camt.053.001.02"><BkToCstmrStmt><Stmt>
<Ntry><Amt Ccy="EUR">119.00</Amt><CdtDbtInd>CRDT</CdtDbtInd><BookgDt><Dt>2026-10-24</Dt></BookgDt>
<NtryDtls><TxDtls><RltdPties><Dbtr><Nm>Kunde GmbH</Nm></Dbtr><DbtrAcct><Id><IBAN>DE02120300000000202051</IBAN></Id></DbtrAcct></RltdPties>
<RmtInf><Ustrd>{a.nummer}</Ustrd></RmtInf></TxDtls></NtryDtls></Ntry>
<Ntry><Amt Ccy="EUR">30.00</Amt><CdtDbtInd>DBIT</CdtDbtInd><BookgDt><Dt>2026-10-24</Dt></BookgDt></Ntry>
</Stmt></BkToCstmrStmt></Document>""".encode()
        erg = bank.importiere(self.m, "camt.xml", xml)
        self.assertEqual((erg["neu"], erg["automatisch"]), (2, 1))
        self.assertEqual(Bankumsatz.objects.get(zahlung__isnull=False).name, "Kunde GmbH")

    def test_kassenbuch_barzahlung_und_unveraenderlich(self):
        b = self.rechnung()
        services.zahlung_buchen(b, Decimal("119"), date.today(), "ba")
        services.kasse_buchen(self.m, "A", Decimal("19"), "Porto")
        self.assertEqual([k.nummer for k in Kassenbuch.objects.order_by("nummer")], [1, 2])
        self.assertEqual(services.kassenstand(self.m), Decimal("100.00"))
        with self.assertRaises(PermissionError):
            Kassenbuch.objects.first().delete()

    def test_datev_export(self):
        from . import datev
        b = self.rechnung()
        services.zahlung_buchen(b, Decimal("119"), date.today(), "ue")
        self.m.datev_zahlungen = True  # Zahlungen im Export eingeschaltet (seit 25.11.2026 aus als Standard)
        daten = datev.export(self.m, date.today().replace(day=1), date.today()).decode("cp1252").splitlines()
        self.assertTrue(daten[0].startswith('EXTF;700;21;Buchungsstapel'))
        self.assertIn("12345", daten[0])
        self.assertEqual(daten[2].split(";")[:9], ["119,00", "S", "EUR", "", "", "", "10072", "8400", ""])
        self.assertEqual(daten[3].split(";")[:8], ["119,00", "S", "EUR", "", "", "", "1200", "10072"])

    def test_masken(self):
        user = get_user_model().objects.create_user("t", password="x" * 14)
        self.client.force_login(user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        for name in ("bank", "kassenbuch", "datev"):
            self.assertEqual(self.client.get(reverse(f"finanzen:{name}")).status_code, 200)
        r = self.client.post(reverse("finanzen:datev"), {"von": "2026-01-01", "bis": "2026-12-31"})
        self.assertIn("EXTF_Buchungsstapel_OKAY", r["Content-Disposition"])
        self.client.post(reverse("finanzen:kassenbuch"), {"art": "E", "betrag": "10,50", "text": "Test"})
        self.assertEqual(Kassenbuch.objects.get().betrag, Decimal("10.50"))
