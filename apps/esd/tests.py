import io
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from pypdf import PdfReader

from apps.kern.models import Mandant
from apps.lager.models import Bewegungsart
from apps.lager.services import buche_manuell
from apps.stammdaten.models import Artikel, Kunde, Steuersatz
from apps.verkauf.models import Beleg, Belegart, Position
from apps.verkauf.pdf import beleg_pdf

from . import services
from .models import ESDKey, KeyStatus, VergabeStatus


@override_settings(SECURE_SSL_REDIRECT=False)
class ESDTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.m2 = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.k1 = Kunde.objects.create(nummer="1", name1="Kunde Eins", email="eins@example.test")
        self.k2 = Kunde.objects.create(nummer="2", name1="Kunde Zwei")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.win = Artikel.objects.create(nummer="WIN11", bezeichnung="Windows 11 Pro", steuersatz=st, vk1=Decimal("120"), esd_key=True)
        self.user = get_user_model().objects.create_user("t", password="x" * 14)
        buche_manuell(self.m, self.win, Bewegungsart.WARENEINGANG, Decimal("50"))  # Rechnungen brauchen Lagerbestand

    def beleg(self, kunde=None, art=Belegart.RECHNUNG, menge="1"):
        b = Beleg.objects.create(mandant=self.m, art=art, kunde=kunde or self.k1)
        Position.objects.create(beleg=b, artikel=self.win, bezeichnung="Windows 11 Pro", menge=Decimal(menge), einzelpreis=Decimal("120"))
        return b

    def test_import_und_bestand_pro_mandant(self):
        neu, doppelt = services.importieren(self.m, self.win, "KEY-A\nKEY-B\n\nVOL-1;3\nKEY-A")
        self.assertEqual((neu, doppelt), (3, 1))
        services.importieren(self.m2, self.win, "KEY-A")  # gleicher Key bei anderem Mandanten ist ein anderer Bestand
        self.assertEqual(services.bestand(self.m, self.win), {"keys": 3, "frei": 5, "gesperrt": 0, "vergeben": 0, "abgelaufen": 0})
        self.assertEqual(services.bestand(self.m2, self.win)["frei"], 1)

    def test_automatische_zuordnung_beim_abschluss_und_pdf(self):
        services.importieren(self.m, self.win, "KEY-A\nKEY-B")
        b = self.beleg(menge="2")
        b.abschliessen()
        self.assertEqual(sorted(v.key.key for v in b.esd_vergaben.all()), ["KEY-A", "KEY-B"])
        self.assertEqual(services.bestand(self.m, self.win)["frei"], 0)
        zeilen = [z.strip() for z in PdfReader(io.BytesIO(beleg_pdf(b))).pages[0].extract_text().splitlines()]
        i = zeilen.index("Lizenzschlüssel:")  # jeder Key in einer eigenen Zeile (Vorgabe des Nutzers 02.12.2026)
        self.assertEqual(zeilen[i + 1:i + 3], ["KEY-A", "KEY-B"])

    def test_rechnung_pdf_erneuern_bewahrt_alte_fassung(self):
        from io import StringIO

        from django.core.management import CommandError, call_command

        from apps.verkauf.models import ERechnungArchiv, ERechnungArchivAlt
        services.importieren(self.m, self.win, "KEY-A")
        b = self.beleg()
        b.abschliessen()
        ERechnungArchiv.objects.create(beleg=b, pdf=b"alt", pdf_sha256="a" * 64)
        out = StringIO()
        call_command("rechnung_pdf_erneuern", b.nummer, stdout=out)
        self.assertIn("VORSCHAU", out.getvalue())
        self.assertEqual(bytes(ERechnungArchiv.objects.get(beleg=b).pdf), b"alt")
        with self.assertRaises(CommandError):
            call_command("rechnung_pdf_erneuern", b.nummer, "--ausfuehren", stdout=StringIO())  # Grund fehlt
        call_command("rechnung_pdf_erneuern", b.nummer, "--ausfuehren", "--grund", "Keys je Zeile", stdout=StringIO())
        alt = ERechnungArchivAlt.objects.get(beleg=b)
        self.assertEqual((bytes(alt.pdf), alt.grund), (b"alt", "Keys je Zeile"))
        self.assertFalse(ERechnungArchiv.objects.filter(beleg=b, pdf_sha256="a" * 64).exists())

    def test_langer_key_wird_nicht_umbrochen(self):
        lang = ["PVNRK-M23CV-8XYYK-4FCV8-W44TG", "2NMBM-24KJ4-GV3FH-DYQ48-F3K86-ABCDE-FGHIJ"]
        services.importieren(self.m, self.win, "\n".join(lang))
        b = self.beleg(menge="2")
        b.abschliessen()
        zeilen = [z.strip() for z in PdfReader(io.BytesIO(beleg_pdf(b))).pages[0].extract_text().splitlines()]
        for key in lang:
            self.assertIn(key, zeilen)
        from apps.kern.test_pdf_seitenrahmen import schriften
        for name, eingebettet in schriften(PdfReader(io.BytesIO(beleg_pdf(b)))):  # PDF/A: kein nicht eingebettetes Courier
            self.assertTrue(eingebettet, name)

    def test_zu_wenig_keys_verhindert_abschluss(self):
        services.importieren(self.m, self.win, "KEY-A")
        b = self.beleg(menge="2")
        with self.assertRaises(ValueError):
            b.abschliessen()
        b.refresh_from_db()
        self.assertFalse(b.abgeschlossen)  # alles zurückgerollt
        self.assertEqual(services.bestand(self.m, self.win)["frei"], 1)
        self.assertEqual(b.esd_vergaben.count(), 0)

    def test_volumenkey_begrenzt_und_nicht_doppelt_an_denselben_kunden(self):
        services.importieren(self.m, self.win, "VOL-1;2")
        b1 = self.beleg(self.k1)
        b1.abschliessen()
        b2 = self.beleg(self.k1)  # derselbe Kunde: Volumenkey darf nicht noch einmal an ihn gehen
        with self.assertRaises(ValueError) as fehler:
            b2.abschliessen()
        self.assertIn("Verkäufer", str(fehler.exception))
        pos = b2.positionen.get()
        with self.assertRaises(ValueError):
            services.zuordnen(pos, 1, erlaube_doppelt=True, bemerkung="")  # Begründung fehlt
        services.zuordnen(pos, 1, erlaube_doppelt=True, bemerkung="Kunde hat Key verloren")  # bewusste Entscheidung
        key = ESDKey.objects.get()
        self.assertEqual((key.vergeben, key.frei), (2, 0))
        b3 = self.beleg(self.k2)  # Volumenkey ist erschöpft
        with self.assertRaises(ValueError):
            b3.abschliessen()

    def test_lieferschein_dann_rechnung_vergibt_nicht_doppelt(self):
        services.importieren(self.m, self.win, "KEY-A\nKEY-B")
        buche_manuell(self.m, self.win, Bewegungsart.WARENEINGANG, Decimal("5"))
        ls = self.beleg(art=Belegart.LIEFERSCHEIN)
        ls.abschliessen()
        self.assertEqual(ls.esd_vergaben.count(), 1)
        re = ls.folgebeleg_erzeugen()
        re.abschliessen()
        self.assertEqual(re.esd_vergaben.count(), 0)  # Key hängt am Lieferschein
        self.assertEqual(services.bestand(self.m, self.win)["frei"], 1)
        text = " ".join(PdfReader(io.BytesIO(beleg_pdf(re))).pages[0].extract_text().split())
        self.assertIn("Lizenzschlüssel: KEY-A", text)  # steht trotzdem auf der Rechnung (eigene Zeile, hier zusammengezogen)

    def test_retoure_freigeben_oder_sperren(self):
        services.importieren(self.m, self.win, "KEY-A\nKEY-B")
        b = self.beleg(menge="2")
        b.abschliessen()
        v1, v2 = list(b.esd_vergaben.order_by("id"))
        services.rueckgabe(v1, "freigeben")
        services.rueckgabe(v2, "sperren")
        self.assertEqual((v1.status, v2.status), (VergabeStatus.FREIGEGEBEN, VergabeStatus.GESPERRT))
        self.assertEqual(services.bestand(self.m, self.win), {"keys": 2, "frei": 1, "gesperrt": 1, "vergeben": 1, "abgelaufen": 0})
        with self.assertRaises(ValueError):
            services.rueckgabe(v1, "freigeben")  # nur einmal
        b2 = self.beleg(self.k2)
        b2.abschliessen()
        self.assertEqual(b2.esd_vergaben.get().key, v1.key)  # freigegebener Key ist wieder vergebbar
        self.assertEqual(ESDKey.objects.get(pk=v2.key_id).status, KeyStatus.GESPERRT)

    def test_masken_und_mail(self):
        self.client.force_login(self.user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        r = self.client.post(reverse("esd:artikel", args=[self.win.pk]), {"keys": "K1\nK2", "max_vergaben": "1"})
        self.assertEqual(ESDKey.objects.count(), 2)
        self.assertContains(self.client.get(reverse("esd:uebersicht")), "WIN11")
        self.assertContains(self.client.get(reverse("esd:artikel", args=[self.win.pk])), "K1")
        b = self.beleg()
        self.client.post(reverse("esd:zuordnen", args=[b.pk]), {"position": b.positionen.get().pk, "anzahl": "1"})
        self.assertEqual(b.esd_vergaben.count(), 1)
        self.assertContains(self.client.get(reverse("esd:beleg", args=[b.pk])), "Key freigeben")
        self.assertContains(self.client.get(reverse("esd:mail", args=[b.pk])), "K1")
        b.abschliessen()  # bereits zugeordnete Position bleibt unverändert
        self.assertEqual(b.esd_vergaben.count(), 1)
        self.assertContains(self.client.get(reverse("verkauf:beleg", args=[b.pk])), "ESD-Keys")
        key = ESDKey.objects.get(key="K2")
        self.client.post(reverse("esd:key_status", args=[key.pk]))
        key.refresh_from_db()
        self.assertEqual(key.status, KeyStatus.GESPERRT)


@override_settings(SECURE_SSL_REDIRECT=False)
class EsdSucheTest(TestCase):
    def test_suchfeld_liefert_nur_software(self):
        from apps.kern.models import Mandant
        from apps.stammdaten.models import Artikel, Kategorie, Steuersatz
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        sw = Kategorie.objects.create(name="Software")
        hw = Kategorie.objects.create(name="Hardware")
        Artikel.objects.create(nummer="S1", bezeichnung="Windows 11 Pro", steuersatz=st, kategorie=sw)
        Artikel.objects.create(nummer="H1", bezeichnung="Windows Tastatur", steuersatz=st, kategorie=hw)
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()
        url = reverse("esd:suche")
        self.assertEqual([t["nummer"] for t in self.client.get(url, {"q": "windows"}).json()["treffer"]], ["S1"])
        self.assertEqual([t["nummer"] for t in self.client.get(url, {"q": "*"}).json()["treffer"]], ["S1"])
        self.assertEqual(self.client.get(url, {"q": "w"}).json()["treffer"], [])


@override_settings(SECURE_SSL_REDIRECT=False)
class CsvImportTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.a = Artikel.objects.create(nummer="21882", bezeichnung="Office", steuersatz=st)
        self.user = get_user_model().objects.create_superuser("t", password="x" * 14)
        self.client.force_login(self.user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def test_import_mit_mandant_artikel_key_anzahl(self):
        daten = "OKAY;21882;AAA-1;1\nOKAY;21882;AAA-2;5\n".encode()
        self.assertEqual(services.csv_importieren(daten), (2, 0, 1))
        self.assertEqual(services.csv_importieren(daten), (0, 2, 1))
        self.a.refresh_from_db()
        self.assertTrue(self.a.esd_key)
        self.assertEqual(ESDKey.objects.get(key="AAA-2").max_vergaben, 5)

    def test_fehler_bricht_alles_ab(self):
        daten = "OKAY;21882;AAA-1;1\nXXX;21882;AAA-2;1\nOKAY;999;AAA-3;1\nOKAY;21882;AAA-4;0\n".encode()
        with self.assertRaises(services.CsvFehler) as ctx:
            services.csv_importieren(daten)
        self.assertEqual(len(ctx.exception.fehler), 3)
        self.assertEqual(ESDKey.objects.count(), 0)

    def test_kopfzeile_und_upload(self):
        from django.core.files.uploadedfile import SimpleUploadedFile
        datei = SimpleUploadedFile("k.csv", "Mandant;Artikel;Key;Anzahl\nOKAY;21882;K-1;2\n".encode("cp1252"))
        r = self.client.post(reverse("admin:esd_esdkey_csv"), {"datei": datei}, follow=True)
        self.assertContains(r, "1 Key(s) für 1 Artikel importiert")


@override_settings(SECURE_SSL_REDIRECT=False)
class WareneingangEsdTest(TestCase):
    def setUp(self):
        from apps.einkauf import services as ek
        from apps.stammdaten.models import Lieferant
        self.ek = ek
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.a = Artikel.objects.create(nummer="WIN", bezeichnung="Windows", steuersatz=st, esd_key=True)
        self.we = ek.wareneingang_anlegen(self.m, Lieferant.objects.create(nummer="L1", name1="API", kurzname="API"))

    def test_esd_artikel_braucht_je_stueck_einen_key(self):
        pos = self.ek.wareneingang_erfassen(self.we, self.a, Decimal("2"), Decimal("50"))
        with self.assertRaises(ValueError):
            self.ek.wareneingang_buchen(self.we)
        pos.esd_keys = "A-1\nA-1"
        pos.save()
        with self.assertRaises(ValueError):  # doppelt
            self.ek.wareneingang_buchen(self.we)
        pos.esd_keys = "A-1\nA-2;5\n"
        pos.save()
        self.ek.wareneingang_buchen(self.we)
        self.assertEqual(sorted(ESDKey.objects.values_list("key", "max_vergaben")), [("A-1", 1), ("A-2", 5)])

    def test_key_schon_im_bestand_wird_abgelehnt(self):
        ESDKey.objects.create(mandant=self.m, artikel=self.a, key="A-1")
        pos = self.ek.wareneingang_erfassen(self.we, self.a, Decimal("1"), Decimal("50"))
        pos.esd_keys = "A-1"
        pos.save()
        with self.assertRaises(ValueError):
            self.ek.wareneingang_buchen(self.we)
