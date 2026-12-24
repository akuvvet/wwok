"""Mehrere Lieferantenrechnungen hochladen, prüfen, speichern (Wunsch des Inhabers 24.12.2026). Alle Daten ausgedacht."""
import tempfile
from datetime import timedelta
from decimal import Decimal as D
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Lieferant, Steuersatz

from . import services
from .models import Lieferantenrechnung
from .test_pdf_erkennung import test_pdf


@override_settings(SECURE_SSL_REDIRECT=False)
class Basis(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.privat = Path(tmp.name)
        ueber = override_settings(PRIVAT_ROOT=self.privat / "privat", MEDIA_ROOT=self.privat / "medien")
        ueber.enable()
        self.addCleanup(ueber.disable)
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", ust_id="DE111222333")
        self.m2 = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel", ust_id="DE444555666")
        self.lf = Lieferant.objects.create(nummer="L1", name1="Musterhandel Technik GmbH", kurzname="MH", ust_id="DE123456789")
        self.heute = timezone.localdate()
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        self.mandant_waehlen(self.m)

    def mandant_waehlen(self, m):
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()

    def pdf(self, nummer="MH-1001", name="rechnung.pdf", zusatz="", lieferant="Musterhandel Technik GmbH",
            ust="DE123456789", netto="100,00", brutto="119,00"):
        text = (f"{lieferant}\nUSt-ID {ust}\nRechnungsnummer: {nummer}\nRechnungsdatum: {self.heute:%d.%m.%Y}\n"
                f"Nettobetrag {netto}\nMwSt 19 % 19,00\nRechnungsbetrag {brutto}\n{zusatz}")
        return SimpleUploadedFile(name, test_pdf(text))

    def hochladen(self, *dateien):
        return self.client.post(reverse("einkauf:rechnung_erechnung"), {"datei": list(dateien)}, follow=True)

    def zwischenablage(self):
        ordner = self.privat / "privat" / "rechnungseingang"
        return list(ordner.iterdir()) if ordner.exists() else []

    def speichern(self, zeile, **abweichend):
        daten = {"pdf": zeile["id"], "lieferant": zeile["lieferant"] or "", "lieferant_text": "",
                 "waehrung": zeile["waehrung"], "wareneingang": zeile["wareneingaenge"], **zeile["werte"], **abweichend}
        return self.client.post(reverse("einkauf:rechnung_neu"), daten, follow=True)


class HochladenTest(Basis):
    def test_mehrere_dateien_je_eine_zeile_ohne_buchung(self):
        r = self.hochladen(self.pdf("MH-1"), self.pdf("MH-2", "zwei.pdf"), SimpleUploadedFile("kaputt.pdf", b"kein pdf"),
                           SimpleUploadedFile("bild.jpg", b"x"))
        zeilen = r.context["zeilen"]
        self.assertEqual([z["status"] for z in zeilen], ["pruefen", "pruefen", "fehler", "fehler"])
        self.assertEqual([z["nummer"] for z in zeilen[:2]], ["MH-1", "MH-2"])
        self.assertFalse(Lieferantenrechnung.objects.exists())  # nie ungefragt
        self.assertEqual(len(self.zwischenablage()), 2)
        self.assertContains(r, "Prüfen und erfassen")

    def test_formular_vorbelegt_mit_kennzeichnung_und_original(self):
        zeile = self.hochladen(self.pdf()).context["zeilen"][0]
        r = self.client.get(reverse("einkauf:rechnungen"), {"pdf": zeile["id"]})
        e = r.context["entwurf"]
        self.assertEqual((e["lieferant"], e["rechnungsnummer"], e["netto"], e["brutto"]), (self.lf.pk, "MH-1001", "100,00", "119,00"))
        self.assertContains(r, "✓ erkannt")
        self.assertContains(r, "nicht erkannt")  # Fälligkeit steht nicht im Text
        url = reverse("einkauf:rechnung_datei", args=[zeile["id"]])
        self.assertContains(r, url)
        datei = self.client.get(url)
        self.assertEqual((datei["Content-Type"], datei["X-Frame-Options"]), ("application/pdf", "SAMEORIGIN"))

    def test_speichern_legt_an_und_loescht_die_zwischenablage(self):
        zeile = self.hochladen(self.pdf()).context["zeilen"][0]
        r = self.speichern(zeile, faellig=(self.heute + timedelta(days=30)).isoformat(), skonto_prozent="3",
                           skonto_bis=(self.heute + timedelta(days=8)).isoformat())
        re_ = Lieferantenrechnung.objects.get()
        self.assertRedirects(r, reverse("einkauf:rechnung", args=[re_.pk]))
        self.assertEqual((re_.quelle, re_.netto, re_.steuer, re_.brutto), ("pdf", D("100"), D("19"), D("119")))
        self.assertEqual((re_.faellig, re_.skonto_prozent, re_.skonto_bis),
                         (self.heute + timedelta(days=30), D("3"), self.heute + timedelta(days=8)))
        self.assertEqual(self.zwischenablage(), [])
        self.speichern(zeile)  # zweiter Klick
        self.assertEqual(Lieferantenrechnung.objects.count(), 1)

    def test_nach_dem_speichern_zurueck_zu_den_offenen_dateien(self):
        zeilen = self.hochladen(self.pdf("MH-1"), self.pdf("MH-2", "zwei.pdf")).context["zeilen"]
        r = self.speichern(zeilen[0])
        self.assertRedirects(r, reverse("einkauf:rechnung_dateien"))
        self.assertEqual([z["status"] for z in r.context["zeilen"]], ["erfasst", "pruefen"])

    def test_unsinniges_skonto_speichert_nichts(self):
        zeile = self.hochladen(self.pdf()).context["zeilen"][0]
        r = self.speichern(zeile, skonto_prozent="3")
        self.assertContains(r, "Skonto bitte mit Prozentsatz")
        self.assertFalse(Lieferantenrechnung.objects.exists())
        self.assertEqual(len(self.zwischenablage()), 1)

    def test_netto_nicht_erkannt_wird_nicht_angenommen(self):
        zeile = self.hochladen(self.pdf()).context["zeilen"][0]
        self.assertContains(self.speichern(zeile, netto=""), "Netto sind Pflicht")
        self.assertFalse(Lieferantenrechnung.objects.exists())

    def test_unbekannter_lieferant_bricht_nicht_ab(self):
        r = self.hochladen(self.pdf(lieferant="Ganz Neu GmbH", ust="DE999888777"), self.pdf("MH-2", "zwei.pdf"))
        erste, zweite = r.context["zeilen"]
        self.assertEqual((erste["status"], erste["lieferant"], zweite["lieferant"]), ("pruefen", None, self.lf.pk))
        self.assertContains(r, "Lieferant nicht erkannt – bitte wählen")
        self.speichern(erste, lieferant=self.lf.pk)
        self.assertEqual(Lieferantenrechnung.objects.get().lieferant, self.lf)

    def test_dublette_wird_gewarnt_und_nicht_doppelt_angelegt(self):
        services.rechnung_erfassen(self.m, self.lf, "MH-1001", self.heute, D("100"), D("119"))
        r = self.hochladen(self.pdf())
        self.assertContains(r, "Dublette")
        zeile = r.context["zeilen"][0]
        self.assertContains(self.client.get(reverse("einkauf:rechnungen"), {"pdf": zeile["id"]}), "Achtung Dublette")
        self.assertContains(self.speichern(zeile), "bereits erfasst")
        self.assertEqual(Lieferantenrechnung.objects.count(), 1)

    def test_wareneingang_und_bestellung_werden_vorgeschlagen(self):
        maus = Artikel.objects.create(typ="A", nummer="1001", bezeichnung="Maus",
                                      steuersatz=Steuersatz.objects.get_or_create(prozent=D("19"), defaults={"bezeichnung": "19"})[0])
        b = services.bestellung_anlegen(self.m, self.lf)
        services.bestellposition(b, maus, D("2"), D("50"))
        services.bestellen(b)
        we = services.wareneingang_anlegen(self.m, self.lf, b)
        services.wareneingang_aus_bestellung(we)
        services.wareneingang_buchen(we)
        offen = services.bestellung_anlegen(self.m, self.lf)
        services.bestellposition(offen, maus, D("1"), D("50"))
        services.bestellen(offen)
        fremd = services.bestellung_anlegen(self.m2, self.lf)
        services.bestellposition(fremd, maus, D("1"), D("50"))
        zeile = self.hochladen(self.pdf(zusatz=f"Ihre Bestellungen {b.nummer} und {offen.nummer}")).context["zeilen"][0]
        self.assertEqual(zeile["wareneingaenge"], [str(we.pk)])
        self.assertEqual(zeile["bestellungen"], [[offen.pk, offen.nummer]])
        self.speichern(zeile)
        self.assertEqual(list(Lieferantenrechnung.objects.get().wareneingaenge.all()), [we])

    def test_anderer_mandant_sieht_die_datei_nicht(self):
        zeile = self.hochladen(self.pdf()).context["zeilen"][0]
        self.mandant_waehlen(self.m2)
        self.assertEqual(self.client.get(reverse("einkauf:rechnung_datei", args=[zeile["id"]])).status_code, 404)
        self.assertEqual(self.client.get(reverse("einkauf:rechnung_dateien")).context["zeilen"], [])
        self.speichern(zeile)
        self.assertFalse(Lieferantenrechnung.objects.exists())

    def test_hinweis_bei_rechnung_an_den_anderen_mandanten(self):
        zeile = self.hochladen(self.pdf(zusatz="Ihre USt-ID DE444555666")).context["zeilen"][0]
        self.assertIn("anderen Mandanten", zeile["hinweise"][-1])

    def test_ohne_datei_und_zu_viele(self):
        self.assertContains(self.client.post(reverse("einkauf:rechnung_erechnung"), follow=True), "Bitte eine XRechnung")
        r = self.hochladen(*[SimpleUploadedFile(f"{i}.xml", b"<a/>") for i in range(21)])
        self.assertContains(r, "Höchstens 20 Dateien")

    def test_zu_grosse_datei(self):
        r = self.hochladen(SimpleUploadedFile("gross.pdf", b"x" * (10 * 1024 * 1024 + 1)))
        self.assertIn("größer als 10 MB", r.context["zeilen"][0]["meldung"])
