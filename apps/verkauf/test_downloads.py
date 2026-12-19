"""Download-Link und Installationsanleitung je Artikel auf Bestellbestätigung, Lieferschein und Rechnung sowie in der Mail."""
from decimal import Decimal
from io import BytesIO

from django.test import TestCase
from pypdf import PdfReader

from apps.kern.models import Mandant
from apps.stammdaten.kopie import ARTIKEL_FELDER
from apps.stammdaten.models import Artikel, Kunde, Steuersatz

from .downloads import download_links, download_text, mit_downloads
from .mail import ausfuellen, platzhalter, vorlage_fehler
from .models import Beleg, Belegart, Mailart, Mailvorlage, Position
from .pdf import beleg_pdf

DOWNLOAD = "https://download.example.com/office-2024/setup.exe"
ANLEITUNG = "https://www.example.com/anleitung/office-2024"


def pdf_text(pdf: bytes) -> str:
    return "\n".join(s.extract_text() or "" for s in PdfReader(BytesIO(pdf)).pages)


class DownloadLinksTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", strasse="Weg 1", plz="42651", ort="Solingen")
        self.k = Kunde.objects.create(nummer="1", name1="Muster GmbH", strasse="Str. 2", plz="10115", ort="Berlin")
        st = Steuersatz.objects.create(bezeichnung="Normal", prozent=Decimal("19"))
        self.office = Artikel.objects.create(nummer="SW1", bezeichnung="Office 2024", steuersatz=st,
                                             download_link=DOWNLOAD, anleitung_link=ANLEITUNG)
        self.maus = Artikel.objects.create(nummer="HW1", bezeichnung="Maus", steuersatz=st)

    def beleg(self, art):
        b = Beleg.objects.create(mandant=self.m, art=art, kunde=self.k)
        for pos, a in enumerate((self.maus, self.office, self.office), 1):  # Office doppelt: Link nur einmal
            Position.objects.create(beleg=b, pos=pos, artikel=a, bezeichnung=a.bezeichnung, einzelpreis=Decimal("10"))
        b.berechne()
        return b

    def test_links_je_artikel_einmal(self):
        self.assertEqual(download_links(self.beleg(Belegart.RECHNUNG)), [("Office 2024", DOWNLOAD, ANLEITUNG)])

    def test_nur_auf_bestellung_lieferschein_rechnung(self):
        for art in (Belegart.AUFTRAG, Belegart.LIEFERSCHEIN, Belegart.NACHLIEFERSCHEIN, Belegart.RECHNUNG):
            with self.subTest(art=art):
                self.assertTrue(download_links(self.beleg(art)))
        for art in (Belegart.ANGEBOT, Belegart.GUTSCHRIFT, Belegart.PROFORMA):
            with self.subTest(art=art):
                self.assertEqual(download_links(self.beleg(art)), [])
        self.assertTrue(download_links(self.beleg(Belegart.ANGEBOT), als_lieferschein=True))

    def test_pdf_zeigt_links(self):
        for art in (Belegart.RECHNUNG, Belegart.LIEFERSCHEIN):
            with self.subTest(art=art):
                text = "".join(pdf_text(beleg_pdf(self.beleg(art))).split())  # pypdf trennt kleine Schrift teils mit Leerzeichen
                self.assertIn("DownloadsundInstallationsanleitungen", text)
                self.assertIn("Download:" + DOWNLOAD, text)
                self.assertIn("Installationsanleitung:" + ANLEITUNG, text)
        angebot = "".join(pdf_text(beleg_pdf(self.beleg(Belegart.ANGEBOT))).split())
        self.assertNotIn(DOWNLOAD, angebot)

    def test_ohne_links_kein_block(self):
        b = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.k)
        Position.objects.create(beleg=b, pos=1, artikel=self.maus, bezeichnung="Maus", einzelpreis=Decimal("10"))
        b.berechne()
        self.assertEqual(download_text(b), "")
        self.assertNotIn("Downloads", pdf_text(beleg_pdf(b)))
        _, text = ausfuellen(self.m, Belegart.RECHNUNG, platzhalter(b))
        self.assertNotIn("Download", text)

    def test_mail_setzt_block_vor_den_gruss(self):
        b = self.beleg(Belegart.RECHNUNG)
        _, text = ausfuellen(self.m, Belegart.RECHNUNG, platzhalter(b))
        self.assertIn(f"  Download: {DOWNLOAD}", text)
        self.assertIn(f"  Installationsanleitung: {ANLEITUNG}", text)
        self.assertLess(text.index(DOWNLOAD), text.index("Mit freundlichen Grüßen"))
        self.assertEqual(text.count(DOWNLOAD), 1)

    def test_mailvorlage_mit_platzhalter(self):
        vorlage = "Hallo,\n\n{downloads}\n\nTschüss"
        self.assertEqual(vorlage_fehler(Belegart.RECHNUNG, "{art}", vorlage), "")
        Mailvorlage.objects.create(mandant=self.m, art=Belegart.RECHNUNG, betreff="{art} {nummer}", text=vorlage)
        _, text = ausfuellen(self.m, Belegart.RECHNUNG, platzhalter(self.beleg(Belegart.RECHNUNG)))
        self.assertTrue(text.startswith("Hallo,\n\nDownloads und Installationsanleitungen:"))
        self.assertEqual(text.count(DOWNLOAD), 1)
        self.assertTrue(text.endswith("Tschüss"))

    def test_esd_mail_bekommt_links(self):
        b = self.beleg(Belegart.RECHNUNG)
        _, text = ausfuellen(self.m, Mailart.ESD, {**platzhalter(b), "keys": "Office 2024:\n  AAAAA-BBBBB"})
        self.assertIn(DOWNLOAD, text)

    def test_mit_downloads_ohne_gruss(self):
        self.assertEqual(mit_downloads("Text", "Block"), "Text\n\nBlock\n")
        self.assertEqual(mit_downloads("Text", ""), "Text")

    def test_ungueltige_adresse_wird_abgelehnt(self):
        self.office.download_link = "kein link"
        with self.assertRaises(Exception):
            self.office.full_clean()

    def test_artikelkopie_uebernimmt_links(self):
        self.assertIn("download_link", ARTIKEL_FELDER)
        self.assertIn("anleitung_link", ARTIKEL_FELDER)
