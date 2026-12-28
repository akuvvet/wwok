"""Produktbilder als Anhang der Angebotsmail: Haken im Artikelstamm, Bilder der P-Artikel, Versand, Grenzen."""
import tempfile
from decimal import Decimal
from io import BytesIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.mail.backends.locmem import EmailBackend
from django.test import TestCase, override_settings
from django.urls import reverse
from PIL import Image

from apps.kern.models import Mandant
from apps.shop import icecat
from apps.stammdaten.forms import ArtikelForm
from apps.stammdaten.kopie import ARTIKEL_FELDER
from apps.stammdaten.models import Artikel, ArtikelBild, Kunde, Lieferant, Preislistenartikel, PreislistenBild, Steuersatz

from . import bildanhang
from .belegauswahl import mail_fortsetzen
from .mail import beleg_senden
from .models import Beleg, Belegart, MailVersand, Position, kopiere_positionen


def bild(kante=100, farbe=(200, 30, 30), format_="PNG", modus="RGB") -> bytes:
    puffer = BytesIO()
    Image.new(modus, (kante, kante // 2), farbe).save(puffer, format_)
    return puffer.getvalue()


@override_settings(SECURE_SSL_REDIRECT=False)
class BildanhangTest(TestCase):
    def setUp(self):
        ordner = tempfile.TemporaryDirectory()
        self.addCleanup(ordner.cleanup)
        for ersatz in (override_settings(MEDIA_ROOT=ordner.name),
                       mock.patch("apps.verkauf.mail.verbindung", lambda mandant: EmailBackend())):
            ersatz.__enter__()
            self.addCleanup(ersatz.__exit__, None, None, None)
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", absender_email="info@okay.test")
        self.k = Kunde.objects.create(nummer="1", name1="Muster GmbH", email="kunde@example.test")
        self.st = Steuersatz.objects.create(bezeichnung="Normal", prozent=Decimal("19"))
        self.gehaeuse = self.artikel("G1", "Gehäuse Tower / schwarz", mitsenden=True, mit_bild=True)
        self.maus = self.artikel("M1", "Maus", mit_bild=True)
        self.l = Lieferant.objects.create(nummer="L1", name1="Kosatec", kurzname="Kosatec")
        self.pl = self.eintrag("B1")
        self.user = get_user_model().objects.create_superuser("chef", "chef@example.test", "x" * 14)
        self.client.force_login(self.user)
        self.client.cookies["wwok_mandant"] = str(self.m.pk)

    def artikel(self, nummer, name, mitsenden=False, mit_bild=False):
        a = Artikel.objects.create(nummer=nummer, bezeichnung=name, steuersatz=self.st, bild_mitsenden=mitsenden)
        if mit_bild:
            ArtikelBild(artikel=a, position=2).bild.save("b.png", ContentFile(bild(farbe=(0, 0, 255))), save=True)
            ArtikelBild(artikel=a, position=1).bild.save("a.png", ContentFile(bild()), save=True)
        return a

    def eintrag(self, bestellnummer, hersteller="Sharkoon", nummer="TG5", lieferant=None):
        return Preislistenartikel.objects.create(lieferant=lieferant or self.l, bestellnummer=bestellnummer, herstellernummer=nummer,
                                                 hersteller=hersteller, bezeichnung="Sharkoon TG5", ek=Decimal("50"))

    def beleg(self, *artikel, art=Belegart.ANGEBOT):
        b = Beleg.objects.create(mandant=self.m, art=art, kunde=self.k)
        for pos, a in enumerate(artikel, 1):
            verweis = {"artikel": a} if isinstance(a, Artikel) else {"preisliste_artikel": a, "typ": "P"}
            Position.objects.create(beleg=b, pos=pos, bezeichnung=a.bezeichnung, einzelpreis=Decimal("10"), **verweis)
        b.berechne()
        return b

    def namen(self, b):
        return [name for name, _ in bildanhang.anhaenge(b)[0]]

    def posten(self, b, aktion, **daten):
        p = b.positionen.get()
        return self.client.post(reverse("verkauf:position_bild", args=[b.pk, p.pk]), {"aktion": aktion, **daten}, follow=True)

    # -- eigene Artikel

    def test_nur_artikel_mit_haken_und_jeder_einmal(self):
        dateien, hinweise = bildanhang.anhaenge(self.beleg(self.maus, self.gehaeuse, self.gehaeuse))
        self.assertEqual(([n for n, _ in dateien], hinweise), (["Gehäuse Tower schwarz.jpg"], []))
        with Image.open(BytesIO(dateien[0][1])) as b:
            self.assertEqual(b.format, "JPEG")
            self.assertGreater(b.getpixel((5, 5))[0], 150)  # Hauptbild (Position 1, rot), nicht das blaue zweite

    def test_komponente_einer_gruppe_zaehlt_mit(self):
        b = self.beleg(self.maus)
        kopf = b.positionen.get()
        Position.objects.create(beleg=b, pos=1, gruppe=kopf, artikel=self.gehaeuse, bezeichnung="Gehäuse", einzelpreis=0)
        self.assertEqual(self.namen(b), ["Gehäuse.jpg"])

    def test_nur_beim_angebot(self):
        for art in (Belegart.AUFTRAG, Belegart.LIEFERSCHEIN, Belegart.RECHNUNG, Belegart.PROFORMA, Belegart.GUTSCHRIFT):
            with self.subTest(art=art):
                self.assertEqual(bildanhang.anhaenge(self.beleg(self.gehaeuse, art=art)), ([], []))

    def test_haken_ohne_bild_oder_datei_haelt_das_angebot_nicht_auf(self):
        dateien, hinweise = bildanhang.anhaenge(self.beleg(self.artikel("X1", "Netzteil", mitsenden=True)))
        self.assertEqual(dateien, [])
        self.assertIn("Netzteil: kein Bild hinterlegt", hinweise[0])
        haupt = self.gehaeuse.bilder.get(position=1)
        haupt.bild.storage.delete(haupt.bild.name)
        dateien, hinweise = bildanhang.anhaenge(self.beleg(self.gehaeuse))
        self.assertEqual(dateien, [])
        self.assertIn("Bilddatei fehlt", hinweise[0])

    def test_groessengrenze(self):
        b = self.beleg(self.gehaeuse)
        dateien, hinweise = bildanhang.anhaenge(b, belegt=bildanhang.MAX_MAIL_BYTES)
        self.assertEqual(dateien, [])
        self.assertIn("größer als 10 MB", hinweise[0])

    def test_verkleinern(self):
        with Image.open(BytesIO(bildanhang.verkleinern(bild(4000)))) as b:
            self.assertEqual(b.size, (1600, 800))
        with Image.open(BytesIO(bildanhang.verkleinern(bild(modus="RGBA", farbe=(0, 0, 0, 0))))) as b:
            self.assertEqual(b.getpixel((5, 5)), (255, 255, 255))  # transparent wird weiß
        with self.assertRaises(bildanhang.KeinBild):
            bildanhang.verkleinern(b"kein bild")

    def test_gleiche_bezeichnung_eindeutige_dateinamen(self):
        zweites = self.artikel("G2", self.gehaeuse.bezeichnung, mitsenden=True, mit_bild=True)
        self.assertEqual(self.namen(self.beleg(self.gehaeuse, zweites)), ["Gehäuse Tower schwarz.jpg", "Gehäuse Tower schwarz 2.jpg"])

    def test_artikelmaske_und_kopie(self):
        self.assertIn("bild_mitsenden", ArtikelForm().fields)
        self.assertIn("bild_mitsenden", ARTIKEL_FELDER)
        r = self.client.get(reverse("stammdaten:artikel_bearbeiten", args=[self.gehaeuse.pk]))
        self.assertContains(r, 'name="bild_mitsenden"', count=1)
        self.assertContains(r, 'data-modaltab="bilder"', count=1)

    # -- Versand

    def test_mail_mit_bild_und_protokoll(self):
        b = self.beleg(self.gehaeuse)
        b.abschliessen()
        r = self.client.get(reverse("verkauf:beleg_mail", args=[b.pk]))
        self.assertContains(r, "1 Produktbild: Gehäuse Tower / schwarz")
        versand = beleg_senden(b, "kunde@example.test", "Angebot", "Text")
        dateien = [(a[0], a[2]) for a in mail.outbox[0].attachments if isinstance(a, tuple)]
        self.assertEqual(dateien, [(f"{b.nummer}.pdf", "application/pdf"), ("Gehäuse Tower schwarz.jpg", "image/jpeg")])
        self.assertEqual(MailVersand.objects.get().anhaenge, f"{b.nummer}.pdf\nGehäuse Tower schwarz.jpg")
        self.assertEqual(versand.bildhinweise, [])

    def test_sammelversand_nimmt_bilder_mit_und_meldet_fehlende(self):
        b = self.beleg(self.gehaeuse, self.artikel("X1", "Netzteil", mitsenden=True))
        b.abschliessen()
        stand = {"offen": [b.pk], "zeilen": [], "versuche": 0}
        mail_fortsetzen(self.m, stand)
        self.assertTrue(stand["zeilen"][0]["ok"], stand)
        self.assertIn("Netzteil: kein Bild hinterlegt", stand["zeilen"][0]["text"])
        self.assertIn("Gehäuse Tower schwarz.jpg", MailVersand.objects.get().anhaenge)

    # -- P-Artikel

    def test_p_artikel_ohne_auswahl_ohne_bild(self):
        b = self.beleg(self.pl)
        self.assertEqual(bildanhang.anhaenge(b), ([], []))
        self.assertContains(self.client.get(reverse("verkauf:beleg", args=[b.pk])), "Bild suchen")

    def test_p_artikel_bild_von_icecat(self):
        b = self.beleg(self.pl)
        antwort = {"data": {"Image": {"HighPic": "https://images.icecat.biz/img/a.jpg"}}}
        with mock.patch.multiple(icecat, _abfrage=mock.Mock(return_value=antwort), bild_laden=mock.Mock(return_value=("jpg", bild(format_="JPEG")))):
            r = self.posten(b, "suchen")
        self.assertContains(r, "Bild gefunden")
        self.assertContains(r, "Herkunft: Icecat")
        self.assertEqual(self.namen(b), ["Sharkoon TG5.jpg"])

    def test_p_artikel_nicht_gefunden_dann_von_hand(self):
        b = self.beleg(self.pl)
        b.abschliessen()  # das Bild gehört zum Produkt: auch am abgeschlossenen Angebot
        with mock.patch.object(icecat, "_abfrage", return_value=None):
            r = self.posten(b, "suchen")
        self.assertContains(r, "Kein Bild gefunden. Bitte das Bild von Hand hochladen.")
        self.assertFalse(PreislistenBild.objects.exists())
        r = self.posten(b, "hochladen", bild=SimpleUploadedFile("tg5.png", bild(), "image/png"))
        self.assertContains(r, "Herkunft: von Hand")
        self.assertEqual(self.namen(b), ["Sharkoon TG5.jpg"])

    def test_icecat_nicht_erreichbar(self):
        with mock.patch.object(icecat, "_abfrage", side_effect=icecat.IcecatFehler("weg")):
            self.assertContains(self.posten(self.beleg(self.pl), "suchen"), "gerade nicht von Icecat laden")

    def test_ungueltige_oder_fehlende_datei(self):
        b = self.beleg(self.pl)
        self.assertContains(self.posten(b, "hochladen"), "zuerst eine Bilddatei")
        self.posten(b, "hochladen", bild=SimpleUploadedFile("x.png", b"kein bild", "image/png"))
        self.assertFalse(PreislistenBild.objects.exists())

    def test_bild_gilt_fuer_das_produkt_bei_allen_lieferanten(self):
        zweiter = Lieferant.objects.create(nummer="L2", name1="API", kurzname="API")
        bildanhang.speichern(self.beleg(self.pl).positionen.get(), bild(), "H")
        anderes = self.eintrag("Z9", hersteller="SHARKOON ", nummer="tg5", lieferant=zweiter)
        self.assertEqual(self.namen(self.beleg(anderes)), ["Sharkoon TG5.jpg"])
        ohne_nummer = self.eintrag("Z10", nummer="")
        self.assertEqual(self.namen(self.beleg(ohne_nummer)), [])
        self.assertNotEqual(PreislistenBild.schluessel_von(ohne_nummer), PreislistenBild.schluessel_von(self.eintrag("Z11", nummer="")))

    def test_umschalten_ersetzen_entfernen(self):
        b = self.beleg(self.pl)
        erstes = bildanhang.speichern(b.positionen.get(), bild(), "H")
        self.posten(b, "umschalten", mitsenden="0")
        self.assertEqual(self.namen(b), [])
        self.posten(b, "umschalten", mitsenden="1")
        self.assertEqual(self.namen(b), ["Sharkoon TG5.jpg"])
        alt, ablage = erstes.bild.name, erstes.bild.storage
        neu = bildanhang.speichern(b.positionen.get(), bild(), "H")
        self.assertEqual(neu.pk, erstes.pk)
        self.assertFalse(ablage.exists(alt))
        self.posten(b, "entfernen")
        self.assertFalse(PreislistenBild.objects.exists())
        self.assertFalse(ablage.exists(neu.bild.name))

    def test_verknuepfter_eigener_artikel(self):
        self.pl.artikel = self.gehaeuse  # Haken im Artikelstamm gilt auch für die Preislistenzeile
        self.pl.save()
        b = self.beleg(self.pl)
        self.assertEqual(self.namen(b), ["Sharkoon TG5.jpg"])
        self.gehaeuse.bild_mitsenden = False
        self.gehaeuse.save()
        self.assertEqual(self.namen(b), [])
        with mock.patch.object(icecat, "_abfrage", side_effect=AssertionError("Icecat nicht nötig")):
            self.posten(b, "suchen")
        self.assertEqual(PreislistenBild.objects.get().quelle, "A")

    def test_bild_bleibt_wenn_die_preislistenzeile_entfaellt(self):
        from apps.einkauf.preislisten import entfernen
        b = self.beleg(self.pl)
        bildanhang.speichern(b.positionen.get(), bild(), "H")
        entfernen(self.l, ["B1"], [self.pl.pk])
        self.assertFalse(Preislistenartikel.objects.exists())
        self.assertEqual(self.namen(b), ["Sharkoon TG5.jpg"])
        self.assertContains(self.posten(b, "umschalten", mitsenden="0"), "Herkunft: von Hand")
        self.assertEqual(self.namen(b), [])
        self.posten(b, "entfernen")
        self.posten(b, "hochladen", bild=SimpleUploadedFile("neu.png", bild(), "image/png"))  # auch ohne Preislistenzeile
        self.assertEqual(self.namen(b), ["Sharkoon TG5.jpg"])
        kopie = self.beleg()
        kopiere_positionen(b, kopie)
        self.assertEqual(self.namen(kopie), ["Sharkoon TG5.jpg"])

    def test_aus_p_wird_eigener_artikel(self):
        from apps.einkauf.services import artikel_aus_preisliste
        b = self.beleg(self.pl)
        bildanhang.speichern(b.positionen.get(), bild(), "H")
        neu = artikel_aus_preisliste(self.pl)
        self.assertEqual((neu.bilder.count(), neu.bild_mitsenden), (1, True))
        self.assertEqual(self.namen(b), ["Sharkoon TG5.jpg"])
        self.assertEqual(self.namen(self.beleg(neu)), ["Sharkoon TG5.jpg"])  # auch neue Angebote mit dem eigenen Artikel

    def test_p_wird_mit_vorhandenem_artikel_verknuepft(self):
        from apps.einkauf.services import artikel_aus_preisliste
        Artikel.objects.filter(pk=self.maus.pk).update(herstellernummer="TG5-LANG")
        Preislistenartikel.objects.filter(pk=self.pl.pk).update(herstellernummer="TG5-LANG")
        self.pl.refresh_from_db()
        b = self.beleg(self.pl)
        bildanhang.speichern(b.positionen.get(), bild(), "H")
        self.assertEqual(artikel_aus_preisliste(self.pl), self.maus)
        self.maus.refresh_from_db()
        self.assertEqual((self.maus.bilder.count(), self.maus.bild_mitsenden), (2, False))  # vorhandener Artikel bleibt unberührt
        self.assertEqual(self.namen(b), ["Sharkoon TG5.jpg"])
        self.posten(b, "umschalten", mitsenden="0")
        self.assertEqual(self.namen(b), [])

    def test_ohne_herstellernummer_kein_fremdes_bild(self):
        eintraege = [self.eintrag(f"E{i}", hersteller="", nummer="") for i in range(3)]
        for e, ean in zip(eintraege, ("4000000000001", "4000000000002", "")):
            e.ean = ean
        antwort = {"data": {"Image": {"HighPic": "https://images.icecat.biz/img/a.jpg"}}}
        with mock.patch.object(icecat, "_abfrage", side_effect=[antwort, None]) as abfrage:
            gefunden = [icecat.produktdaten(e).gefunden for e in eintraege]
            self.assertTrue(icecat.produktdaten(eintraege[0]).gefunden)  # gemerkt, keine neue Abfrage
        self.assertEqual((gefunden, abfrage.call_count), ([True, False, False], 2))

    def test_verknuepfter_artikel_mit_haken_ohne_bild_warnt(self):
        self.pl.artikel = self.artikel("X1", "Netzteil", mitsenden=True)
        self.pl.save()
        self.assertContains(self.client.get(reverse("verkauf:beleg", args=[self.beleg(self.pl).pk])), "keines hinterlegt")

    def test_andere_belegart_und_fremder_mandant(self):
        b = self.beleg(self.pl, art=Belegart.AUFTRAG)
        self.assertContains(self.posten(b, "suchen"), "nur am Angebot")
        fremd = Beleg.objects.create(mandant=Mandant.objects.create(kurzname="ZONE", firmenname="ZONE"), art=Belegart.ANGEBOT, kunde=self.k)
        p = Position.objects.create(beleg=fremd, pos=1, typ="P", preisliste_artikel=self.pl, bezeichnung="x", einzelpreis=1)
        self.assertEqual(self.client.post(reverse("verkauf:position_bild", args=[fremd.pk, p.pk]), {"aktion": "suchen"}).status_code, 404)

    def test_anzeige_am_angebot(self):
        r = self.client.get(reverse("verkauf:beleg", args=[self.beleg(self.gehaeuse, self.artikel("X1", "Netzteil", mitsenden=True)).pk]))
        self.assertContains(r, "Bild geht mit", count=1)
        self.assertContains(r, "keines hinterlegt", count=1)
