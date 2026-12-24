"""Fotos bei der Annahme, Statuslink für den Kunden, Kostenvoranschlag und Artikelsuche in der Annahme (Auftrag 24.12.2026)."""
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail as djmail
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import get_resolver, reverse
from PIL import Image

from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde
from apps.verkauf.mail import PLATZHALTER, STANDARD, vorlage_fehler
from apps.verkauf.models import Mailart

from . import services
from .models import Freigabe, Reparatur, ReparaturFoto, Status

MAILARTEN = (Mailart.REPARATUR_ANGENOMMEN, Mailart.REPARATUR_LAEUFT, Mailart.REPARATUR_FERTIG)


def bilddatei(name="foto.jpg", groesse=(2400, 1200), format="JPEG", modus="RGB"):
    puffer = BytesIO()
    Image.new(modus, groesse, (200, 30, 30) if modus == "RGB" else (200, 30, 30, 0)).save(puffer, format)
    return SimpleUploadedFile(name, puffer.getvalue(), content_type="image/jpeg")


@override_settings(SECURE_SSL_REDIRECT=False)
class Basis(TestCase):
    def setUp(self):
        ordner = tempfile.TemporaryDirectory()
        self.addCleanup(ordner.cleanup)
        self.medien, self.privat = Path(ordner.name) / "medien", Path(ordner.name) / "privat"
        ueber = override_settings(MEDIA_ROOT=self.medien, PRIVAT_ROOT=self.privat)
        ueber.enable()
        self.addCleanup(ueber.disable)
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", telefon="0201 / 12 34-5", farbe="#15803d",
                                        strasse="Firmenweg 1")
        self.zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.kunde = Kunde.objects.create(nummer="1", name1="Geheimkunde GmbH", strasse="Kundenstr. 7", plz="45127",
                                          ort="Kundenort", email="k@example.test", telefon="0170 999999")
        self.user = get_user_model().objects.create_user("t", password="x" * 14)

    def anmelden(self, mandant=None):
        self.client.force_login(self.user)
        s = self.client.session
        s["mandant_id"] = (mandant or self.m).pk
        s.save()

    def annehmen(self, **kw):
        return services.annehmen(self.m, self.kunde, "Notebook Lenovo", "Geheimfehler", seriennummer="SN-GEHEIM",
                                 zubehoer="Geheimtasche", **kw)

    def dateien(self, ordner):
        return [p for p in ordner.rglob("*") if p.is_file()]


class StatusseiteTest(Basis):
    def url(self, r):
        return reverse("werkstatt:kundenstatus", args=[r.status_token])

    def test_token_ist_lang_und_je_auftrag_verschieden(self):
        a, b = self.annehmen(), self.annehmen()
        self.assertNotEqual(a.status_token, b.status_token)
        self.assertGreaterEqual(len(a.status_token), 40)
        self.assertEqual(a.status_am, date.today())

    def test_ohne_anmeldung_nur_stand_und_keine_personenbezogenen_daten(self):
        r = self.annehmen()
        r.interne_notiz, r.kv_betrag = "Geheimnotiz", Decimal("123.45")
        r.save()
        antwort = self.client.get(self.url(r))
        self.assertEqual(antwort.status_code, 200)
        for text in (r.nummer, "OKAY Computer", "Notebook Lenovo", "Angenommen", f"{date.today():%d.%m.%Y}", "0201 / 12 34-5",
                     'href="tel:020112345"', "#15803d", 'content="noindex, nofollow"'):
            self.assertContains(antwort, text)
        for text in ("Geheimkunde", "Kundenstr", "Kundenort", "45127", "k@example.test", "0170", "SN-GEHEIM", "Geheimfehler",
                     "Geheimtasche", "Geheimnotiz", "123,45", "123.45", "Firmenweg", "/fotos/", "<form", "<nav"):
            self.assertNotContains(antwort, text)
        self.assertEqual(antwort["X-Robots-Tag"], "noindex, nofollow")
        self.assertEqual(antwort["Cache-Control"], "no-store")

    def test_fortschritt_je_status(self):
        r = self.annehmen()
        for status, erreicht, wortlaut in ((Status.ANGENOMMEN, 1, "Angenommen"), (Status.IN_REPARATUR, 2, "In Reparatur"),
                                           (Status.WARTET, 2, "Wartet auf Teile"), (Status.RMA, 2, "Hersteller"),
                                           (Status.FERTIG, 3, "abholbereit"), (Status.ABGEHOLT, 3, "Abgeholt"),
                                           (Status.STORNIERT, 0, "Storniert")):
            r.status = status
            r.save()
            antwort = self.client.get(self.url(r))
            self.assertContains(antwort, wortlaut)
            self.assertEqual(antwort.content.decode().count('class="erreicht'), erreicht, status)

    def test_datum_folgt_dem_status_auch_ohne_status_setzen(self):
        r = self.annehmen()
        Reparatur.objects.filter(pk=r.pk).update(status_am=date(2026, 1, 1))
        r.refresh_from_db()
        r.interne_notiz = "x"
        r.save()
        self.assertEqual(r.status_am, date(2026, 1, 1))  # ohne Statuswechsel bleibt das Datum
        r.status = Status.RMA
        r.save(update_fields=["status"])
        r.refresh_from_db()
        self.assertEqual(r.status_am, date.today())

    def test_falsches_token_ist_404(self):
        r = self.annehmen()
        for token in ("gibtesnicht", r.status_token[:-1], str(r.pk)):
            self.assertEqual(self.client.get(f"/werkstatt/status/{token}/").status_code, 404, token)
        self.assertEqual(self.client.post(self.url(r)).status_code, 405)  # nur lesen

    def test_alle_anderen_werkstattseiten_nur_mit_anmeldung(self):
        r = self.annehmen()
        foto = services.foto_speichern(r, bilddatei())
        werte = {"reparatur_id": r.pk, "position_id": 1, "foto_id": foto.pk, "beleg_id": 1, "art": "annahme"}
        muster = get_resolver().namespace_dict["werkstatt"][1].url_patterns
        geprueft = 0
        for m in muster:
            if m.name == "kundenstatus":
                continue
            url = reverse(f"werkstatt:{m.name}", kwargs={k: werte[k] for k in m.pattern.converters})
            for antwort in (self.client.get(url), self.client.post(url)):
                if antwort.status_code != 405:
                    self.assertEqual(antwort.status_code, 302, url)
                    self.assertTrue(antwort["Location"].startswith("/konto/login/"), url)
            geprueft += 1
        self.assertGreaterEqual(geprueft, 15)

    def test_detailseite_zeigt_den_link(self):
        self.anmelden()
        r = self.annehmen()
        self.assertContains(self.client.get(reverse("werkstatt:detail", args=[r.pk])), "http://testserver" + self.url(r))


class StatuslinkMailTest(Basis):
    def setUp(self):
        super().setUp()
        self.m.smtp_host, self.m.absender_email = "smtp.example.test", "a@okay.test"
        self.m.save()

    def test_platzhalter_in_den_drei_mailarten_gueltig(self):
        for art in MAILARTEN:
            self.assertIn("statuslink", PLATZHALTER[art])
            self.assertIn("Den aktuellen Stand sehen Sie hier: {statuslink}", STANDARD[art][1])
            self.assertEqual(vorlage_fehler(art, *STANDARD[art]), "")
        self.assertIn("{statuslink}", vorlage_fehler(Mailart.RECHNUNG, "x", "{statuslink}"))

    def test_statusmail_aus_der_maske_traegt_die_adresse_der_anfrage(self):
        self.anmelden()
        r = self.annehmen()
        with mock.patch("apps.verkauf.mail.verbindung", return_value=None):
            self.client.post(reverse("werkstatt:status", args=[r.pk]), {"status": Status.FERTIG, "mail": "on"})
            self.assertIn(f"http://testserver/werkstatt/status/{r.status_token}/", djmail.outbox[-1].body)
            self.client.post(reverse("werkstatt:annahme"), {"kundennummer": "1", "geraet": "PC", "fehler": "f", "mail": "on"})
        neu = Reparatur.objects.latest("id")
        self.assertIn(f"http://testserver/werkstatt/status/{neu.status_token}/", djmail.outbox[-1].body)

    @override_settings(ALLOWED_HOSTS=["localhost", "erp.example.test"])
    def test_ohne_anfrage_gilt_die_adresse_aus_allowed_hosts(self):
        r = self.annehmen()
        self.assertEqual(services.statuslink(r), f"https://erp.example.test/werkstatt/status/{r.status_token}/")


class FotoTest(Basis):
    def setUp(self):
        super().setUp()
        self.anmelden()
        self.r = self.annehmen()

    def hochladen(self, *dateien):
        return self.client.post(reverse("werkstatt:fotos", args=[self.r.pk]), {"fotos": list(dateien)}, follow=True)

    def test_hochladen_verkleinert_und_liegt_nicht_unter_medien(self):
        self.hochladen(bilddatei(), bilddatei("b.png", (100, 50), "PNG", "RGBA"))
        self.assertEqual(self.r.fotos.count(), 2)
        gross, klein = self.r.fotos.all()
        with Image.open(gross.bild.path) as b, Image.open(gross.vorschau.path) as v:
            self.assertEqual((b.size, v.size, b.format), ((1600, 800), (320, 160), "JPEG"))
        with Image.open(klein.bild.path) as b:
            self.assertEqual((b.size, b.getpixel((0, 0))), ((100, 50), (255, 255, 255)))  # nicht vergrößert, Transparenz weiß
        self.assertEqual(len(self.dateien(self.privat)), 4)
        self.assertEqual(self.dateien(self.medien), [])
        self.assertEqual(gross.hochgeladen_von, self.user)

    def test_kein_bild_und_zu_gross_werden_abgelehnt(self):
        antwort = self.hochladen(SimpleUploadedFile("x.jpg", b"<script>", content_type="image/jpeg"),
                                 bilddatei("t.bmp", (20, 20), "BMP"), bilddatei("gut.jpg", (20, 20)))
        self.assertContains(antwort, "x.jpg: kein lesbares Bild")
        self.assertContains(antwort, "t.bmp: kein lesbares Bild")
        self.assertEqual(self.r.fotos.count(), 1)  # das gute Foto geht trotzdem durch
        with mock.patch.object(services, "MAX_FOTO_BYTES", 100):
            with self.assertRaisesMessage(ValueError, "größer als"):
                services.foto_speichern(self.r, bilddatei())
        self.assertEqual(self.r.fotos.count(), 1)

    def test_zu_viele_pixel_werden_vor_dem_entpacken_abgelehnt(self):
        with mock.patch.object(services, "MAX_FOTO_PIXEL", 1_000_000):
            self.assertContains(self.hochladen(bilddatei()), "Megapixel")
        self.assertEqual(self.r.fotos.count(), 0)

    def test_hoechstens_zehn_fotos_je_anfrage(self):
        antwort = self.hochladen(*[bilddatei(f"{i}.jpg", (20, 20)) for i in range(12)])
        self.assertContains(antwort, "2 Foto(s) wurden nicht gespeichert")
        self.assertEqual(self.r.fotos.count(), 10)

    def test_ohne_datei_meldung(self):
        self.assertContains(self.hochladen(), "Bitte zuerst ein Foto wählen.")

    def test_anzeige_und_auslieferung_nur_fuer_den_eigenen_mandanten(self):
        foto = services.foto_speichern(self.r, bilddatei())
        url = reverse("werkstatt:foto", args=[self.r.pk, foto.pk])
        vorschau = reverse("werkstatt:foto_vorschau", args=[self.r.pk, foto.pk])
        seite = self.client.get(reverse("werkstatt:detail", args=[self.r.pk]))
        self.assertContains(seite, vorschau)
        self.assertContains(seite, 'accept="image/*" capture="environment" multiple')
        antwort = self.client.get(url)
        self.assertEqual((antwort.status_code, antwort["Content-Type"]), (200, "image/jpeg"))
        self.assertTrue(b"".join(antwort.streaming_content).startswith(b"\xff\xd8"))
        anderer = self.annehmen()  # Foto nur über den eigenen Auftrag
        self.assertEqual(self.client.get(reverse("werkstatt:foto", args=[anderer.pk, foto.pk])).status_code, 404)
        self.anmelden(self.zone)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.client.get(vorschau).status_code, 404)
        self.client.post(reverse("werkstatt:foto_loeschen", args=[self.r.pk, foto.pk]))
        self.assertTrue(ReparaturFoto.objects.filter(pk=foto.pk).exists())

    def test_loeschen_entfernt_die_dateien(self):
        foto = services.foto_speichern(self.r, bilddatei())
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse("werkstatt:foto_loeschen", args=[self.r.pk, foto.pk]))
        self.assertEqual(ReparaturFoto.objects.count(), 0)
        self.assertEqual(self.dateien(self.privat), [])

    def test_abgeschlossener_auftrag_bleibt_unveraendert(self):
        foto = services.foto_speichern(self.r, bilddatei())
        for status in (Status.ABGEHOLT, Status.STORNIERT):
            Reparatur.objects.filter(pk=self.r.pk).update(status=status)
            url = reverse("werkstatt:foto_loeschen", args=[self.r.pk, foto.pk])
            self.assertContains(self.client.post(url, follow=True), "abgeschlossen")
            self.assertContains(self.hochladen(bilddatei()), "abgeschlossen")
            self.assertEqual(self.r.fotos.count(), 1)
            self.assertNotContains(self.client.get(reverse("werkstatt:detail", args=[self.r.pk])), url)

    def test_fotos_bei_der_annahme(self):
        antwort = self.client.post(reverse("werkstatt:annahme"), {
            "kundennummer": "1", "geraet": "PC", "fehler": "f",
            "fotos": [bilddatei(), SimpleUploadedFile("x.txt", b"text")]}, follow=True)
        neu = Reparatur.objects.latest("id")
        self.assertEqual(neu.fotos.count(), 1)
        self.assertContains(antwort, "x.txt: kein lesbares Bild")

    def test_annahmeseite_mit_fotofeld_artikelsuche_und_scan(self):
        seite = self.client.get(reverse("werkstatt:annahme"))
        for text in ('enctype="multipart/form-data"', 'accept="image/*" capture="environment" multiple', 'id="wsliste"',
                     reverse("verkauf:api_artikel"), 'name="seriennummer"', "BarcodeDetector", "keine Namen, Passwörter oder PINs"):
            self.assertContains(seite, text)


class KostenvoranschlagTest(Basis):
    def setUp(self):
        super().setUp()
        self.anmelden()
        self.r = self.annehmen()

    def senden(self, **daten):
        return self.client.post(reverse("werkstatt:kostenvoranschlag", args=[self.r.pk]), daten, follow=True)

    def liste(self):
        return self.client.get(reverse("werkstatt:liste"))

    def test_eintragen_wartet_und_freigeben(self):
        self.assertNotContains(self.liste(), "wartet auf Freigabe")
        self.senden(kv_betrag="149,9")
        self.r.refresh_from_db()
        self.assertEqual((self.r.kv_betrag, self.r.kv_datum, self.r.kv_freigabe, self.r.kv_freigabe_am),
                         (Decimal("149.90"), date.today(), Freigabe.OFFEN, None))
        self.assertContains(self.liste(), "wartet auf Freigabe")
        seite = self.senden(kv_betrag="149,90", kv_datum=date.today().isoformat(), kv_freigabe="freigegeben",
                            kv_notiz="freigegeben per Telefon")
        self.r.refresh_from_db()
        self.assertEqual((self.r.kv_freigabe, self.r.kv_freigabe_am), (Freigabe.FREIGEGEBEN, date.today()))
        self.assertContains(seite, 'value="freigegeben per Telefon"')
        self.assertContains(seite, 'value="149,90"')
        self.assertEqual(self.r.kv_brutto, Decimal("178.38"))  # netto erfasst, Endbetrag brutto wird gezeigt
        self.assertContains(seite, "Endbetrag brutto 178,38")
        self.assertNotContains(self.liste(), "wartet auf Freigabe")

    def test_deutsche_schreibweise_und_mehrdeutiges(self):
        for eingabe, erwartet in (("1.200,50", "1200.50"), ("1200,5", "1200.50"), ("12.50", "12.50"), ("1200", "1200.00")):
            self.senden(kv_betrag=eingabe)
            self.r.refresh_from_db()
            self.assertEqual(self.r.kv_betrag, Decimal(erwartet), eingabe)
        self.assertContains(self.senden(kv_betrag="1.200"), "mehrdeutig")
        self.r.refresh_from_db()
        self.assertEqual(self.r.kv_betrag, Decimal("1200.00"))  # unverändert

    def test_alles_leer_entfernt_den_voranschlag(self):
        self.senden(kv_betrag="10")
        self.senden(kv_betrag="", kv_freigabe="offen")
        self.r.refresh_from_db()
        self.assertEqual((self.r.kv_betrag, self.r.kv_datum, self.r.kv_freigabe), (None, None, ""))

    def test_fehleingaben_werden_abgelehnt(self):
        morgen = (date.today() + timedelta(days=1)).isoformat()
        gestern = (date.today() - timedelta(days=1)).isoformat()
        for daten, meldung in (
                ({"kv_betrag": "0"}, "größer als 0"), ({"kv_betrag": "-5"}, "größer als 0"), ({"kv_betrag": "abc"}, "Ungültige Zahl"),
                ({"kv_freigabe": "freigegeben"}, "Betrag"), ({"kv_betrag": "5", "kv_datum": morgen}, "Zukunft"),
                ({"kv_betrag": "5", "kv_datum": "31.02."}, "Ungültiges Datum"),
                ({"kv_betrag": "5", "kv_freigabe": "vielleicht"}, "Unbekannte Freigabe"),
                ({"kv_betrag": "5", "kv_freigabe": "abgelehnt", "kv_freigabe_am": gestern}, "vor dem Kostenvoranschlag")):
            self.assertContains(self.senden(**daten), meldung)
        self.r.refresh_from_db()
        self.assertIsNone(self.r.kv_betrag)

    def test_beendeter_auftrag_wartet_nicht_mehr(self):
        self.senden(kv_betrag="10")
        Reparatur.objects.filter(pk=self.r.pk).update(status=Status.STORNIERT)
        self.assertNotContains(self.client.get(reverse("werkstatt:liste"), {"status": "alle"}), "wartet auf Freigabe")

    def test_anderer_mandant_darf_nicht(self):
        self.anmelden(self.zone)
        self.assertEqual(self.senden(kv_betrag="10").status_code, 404)

    def test_statusseite_bietet_keine_freigabe(self):
        self.senden(kv_betrag="10")
        self.client.logout()
        seite = self.client.get(reverse("werkstatt:kundenstatus", args=[self.r.status_token]))
        self.assertNotContains(seite, "Freigabe")
        self.assertNotContains(seite, "<form")
