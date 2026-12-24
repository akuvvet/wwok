"""Versandliste (Etiketten in Serie, Versandmail, Sammel-PDF) und Packkontrolle. DHL, Mail und Shop sind immer ersetzt."""
import io
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone
from pypdf import PdfReader
from reportlab.pdfgen import canvas

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Kunde, Steuersatz

from . import dhl
from . import versandliste as vl
from .mail import SAMMELVERSAND_MAX, MailFehler
from .models import Beleg, Belegart, Position, Versand


def etikett_pdf() -> bytes:
    puffer = io.BytesIO()
    c = canvas.Canvas(puffer)
    c.drawString(20, 20, "Etikett")
    c.showPage()
    c.save()
    return puffer.getvalue()


def label_ok(v):
    v.sendungsnummer = f"0034{v.beleg_id:08d}"
    v.label = etikett_pdf()
    v.dhl_erzeugt = True
    v.save()


class Basis(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", strasse="Hauptstr. 1", plz="42651", ort="Solingen")
        self.anderer = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.kunde = Kunde.objects.create(nummer="1", name1="Muster GmbH", strasse="Weg 5", plz="10115", ort="Berlin",
                                          email="kunde@example.test")
        self.artikel = Artikel.objects.create(nummer="SSD1", bezeichnung="SSD 1 TB", typ="A", steuersatz=self.st,
                                              ean="0401234567890", herstellernummer="MZ-1T", gewicht_kg=Decimal("0.2"))
        self.client.force_login(get_user_model().objects.create_user("packer", password="x"))
        self.waehle(self.m)
        self.nr = 0
        self.label = mock.patch("apps.verkauf.dhl.label_erzeugen", side_effect=label_ok).start()
        self.mail = mock.patch("apps.verkauf.versand.senden_an").start()
        self.shop_client = mock.patch("apps.shop.tracking.ShopwareClient").start()
        self.addCleanup(mock.patch.stopall)

    def waehle(self, mandant):
        s = self.client.session
        s["mandant_id"] = mandant.pk
        s.save()

    def ls(self, mandant=None, typ="A", artikel=None, menge=2, abgeschlossen=True, tage=0, **felder):
        self.nr += 1
        werte = {"versandanschrift": "Muster GmbH\nMusterweg 5\n10115 Berlin", **felder}
        b = Beleg.objects.create(mandant=mandant or self.m, art=Belegart.LIEFERSCHEIN, kunde=self.kunde,
                                 nummer=f"LS{self.nr:04d}", **werte)
        artikel = artikel or (self.artikel if typ == "A" else None)
        Position.objects.create(beleg=b, typ=typ, artikel=artikel, bezeichnung=artikel.bezeichnung if artikel else "Montage",
                                menge=Decimal(menge), einzelpreis=Decimal("10"))
        Beleg.objects.filter(pk=b.pk).update(abgeschlossen=abgeschlossen,
                                             abgeschlossen_am=timezone.now() - timedelta(days=tage) if abgeschlossen else None)
        b.refresh_from_db()
        return b

    def erzeugen(self, belege, mail=True, **extra):
        daten = {"beleg": [b.pk for b in belege], **extra}
        if mail:
            daten["mail"] = "1"
        return self.client.post(reverse("verkauf:versand_etiketten"), daten, follow=True)


class ListeTest(Basis):
    def test_nur_offene_abgeschlossene_lieferscheine_des_mandanten(self):
        offen = self.ls()
        self.ls(abgeschlossen=False)
        self.ls(mandant=self.anderer)
        self.ls(versandart="Selbstabholung")
        self.ls(typ="L")  # nur Leistung: nichts zu verschicken
        self.ls(tage=vl.TAGE + 1)  # Altbestand
        Versand.objects.create(beleg=self.ls())
        berechnet = self.ls()
        re = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.kunde)
        re.lieferscheine.add(berechnet)
        Versand.objects.create(beleg=re)
        self.assertEqual(vl.zu_versenden(self.m), [offen])

    def test_seite_mit_gewicht_produkt_und_rueckfrage(self):
        b = self.ls()
        antwort = self.client.get(reverse("verkauf:versandliste"))
        self.assertContains(antwort, b.nummer)
        self.assertContains(antwort, "10115 Berlin")
        self.assertContains(antwort, 'value="0,40"')
        self.assertContains(antwort, 'value="kleinpaket" selected')
        self.assertContains(antwort, "data-frage=")
        self.assertContains(antwort, "Versandmail senden")


class EtikettenTest(Basis):
    def test_erzeugen_mit_mail_und_sammel_pdf(self):
        a, b = self.ls(), self.ls()
        antwort = self.erzeugen([a, b], **{f"gewicht_{a.pk}": "2,5", f"produkt_{a.pk}": "paket"})
        self.assertContains(antwort, "2 Etikett(en) erzeugt")
        self.assertEqual(self.label.call_count, 2)
        self.assertEqual(self.mail.call_count, 2)
        va = a.versendungen.get()
        self.assertEqual((va.gewicht_kg, va.produkt, va.kauf_status), (Decimal("2.5"), "paket", ""))
        self.assertIsNotNone(va.mail_gesendet)
        ids = [va.pk, b.versendungen.get().pk]
        pdf = self.client.get(reverse("verkauf:versand_sammel_pdf"), {"v": ids})
        self.assertEqual(pdf["Content-Type"], "application/pdf")
        self.assertEqual(len(PdfReader(io.BytesIO(pdf.content)).pages), 2)
        self.assertEqual(Versand.objects.filter(gedruckt_am__isnull=False).count(), 2)
        aus_der_liste = self.client.post(reverse("verkauf:versand_sammel_pdf"), {"v": ids})
        self.assertEqual(aus_der_liste["Content-Type"], "application/pdf")
        self.waehle(self.anderer)  # fremde Etiketten gibt es nicht
        self.assertEqual(self.client.get(reverse("verkauf:versand_sammel_pdf"), {"v": ids}).status_code, 302)

    def test_kein_zweites_label(self):
        a = self.ls()
        self.erzeugen([a])
        antwort = self.erzeugen([a])  # erneutes Absenden
        self.assertContains(antwort, "kein zweites Etikett")
        self.assertEqual((self.label.call_count, a.versendungen.count()), (1, 1))

    def test_fehler_stoppt_die_anderen_nicht(self):
        a, b = self.ls(), self.ls()

        def nur_b(v):
            if v.beleg_id == a.pk:
                raise dhl.DhlFehler("DHL meldet 400: Anschrift ungültig")
            label_ok(v)

        self.label.side_effect = nur_b
        antwort = self.erzeugen([a, b])
        self.assertContains(antwort, "Anschrift ungültig")
        self.assertEqual((a.versendungen.count(), b.versendungen.count(), self.mail.call_count), (0, 1, 1))
        self.assertIn(a, vl.zu_versenden(self.m))  # kann erneut versucht werden

    def test_unklare_antwort_behaelt_den_eintrag(self):
        a = self.ls()
        self.label.side_effect = dhl.DhlFehler("DHL nicht erreichbar oder unlesbare Antwort: timed out")
        antwort = self.erzeugen([a])
        self.assertContains(antwort, "Unklar")
        self.assertEqual(a.versendungen.get().kauf_status, Versand.UNKLAR)
        self.erzeugen([a])
        self.assertEqual(self.label.call_count, 1)

    def test_fremder_und_offener_lieferschein_werden_nicht_gekauft(self):
        fremd, offen = self.ls(mandant=self.anderer), self.ls(abgeschlossen=False)
        self.erzeugen([fremd, offen])
        self.label.assert_not_called()
        self.assertFalse(Versand.objects.exists())

    def test_ungueltiges_gewicht(self):
        a = self.ls()
        antwort = self.erzeugen([a], **{f"gewicht_{a.pk}": "schwer"})
        self.assertContains(antwort, "Ungültige Zahl")
        self.label.assert_not_called()

    def test_zeitlimit_setzt_im_naechsten_abschnitt_fort(self):
        belege = [self.ls(), self.ls()]
        stand = vl.lauf_beginnen([(b.pk, "1", "paket") for b in belege], False)
        vl.lauf_fortsetzen(self.m, stand, None, lambda t: Decimal(t), zeitlimit=0)
        self.assertEqual((len(stand["zeilen"]), len(stand["offen"])), (1, 1))
        vl.lauf_fortsetzen(self.m, stand, None, lambda t: Decimal(t), zeitlimit=0)
        self.assertEqual((len(stand["zeilen"]), len(stand["offen"]), self.label.call_count), (2, 0, 2))

    def test_weiter_ueber_die_seite(self):
        belege = [self.ls(), self.ls()]
        with mock.patch.object(vl.lauf_fortsetzen, "__defaults__", (0,)):
            antwort = self.erzeugen(belege)
            self.assertContains(antwort, "Noch 1 offen")
            antwort = self.client.post(reverse("verkauf:versand_weiter"), follow=True)
        self.assertContains(antwort, "2 Etikett(en) erzeugt")


class MailTest(Basis):
    def test_ohne_haken_keine_mail(self):
        self.erzeugen([self.ls()], mail=False)
        self.mail.assert_not_called()

    def test_grenze_je_lauf_und_nachholen(self):
        belege = [self.ls() for _ in range(SAMMELVERSAND_MAX + 2)]
        antwort = self.erzeugen(belege)
        self.assertContains(antwort, f"höchstens {SAMMELVERSAND_MAX} Mails je Lauf")
        self.assertEqual(self.mail.call_count, SAMMELVERSAND_MAX)
        self.assertContains(self.client.get(reverse("verkauf:versandliste")), "2 × Mail offen")
        offen = list(Versand.objects.filter(mail_gesendet__isnull=True).values_list("pk", flat=True))
        self.client.post(reverse("verkauf:versand_nachholen"), {"v": offen, "aktion": "mail"})
        self.assertEqual(self.mail.call_count, SAMMELVERSAND_MAX + 2)
        self.assertFalse(Versand.objects.filter(mail_gesendet__isnull=True).exists())

    def test_mailfehler_laesst_das_label_und_bleibt_offen(self):
        self.mail.side_effect = MailFehler("SMTP aus")
        a = self.ls()
        antwort = self.erzeugen([a])
        self.assertContains(antwort, "Mail offen: SMTP aus")
        self.assertIsNone(a.versendungen.get().mail_gesendet)


class SperreTest(Basis):
    def test_liste_laedt_die_etiketten_nicht(self):
        self.erzeugen([self.ls()], mail=False)
        self.assertIn("label", vl.versendet(self.m)[0].get_deferred_fields())

    def test_mail_nachholen_liest_die_sendung_neu(self):
        a = self.ls()
        self.erzeugen([a], mail=False)
        v = a.versendungen.get()
        self.assertTrue(vl.mail_nachholen(v.pk, None, {"mails": 0})[0])
        self.assertIsNone(vl.mail_nachholen(v.pk, None, {"mails": 0}))  # inzwischen gesendet (zweiter Tab)
        self.assertEqual(self.mail.call_count, 1)


class EinzelversandTest(Basis):
    def dhl(self, beleg, **daten):
        return self.client.post(reverse("verkauf:beleg_versand", args=[beleg.pk]), {"aktion": "dhl", "gewicht": "", **daten},
                                follow=True)

    def seite(self, beleg):
        return self.client.get(reverse("verkauf:beleg_versand", args=[beleg.pk]))

    def test_unklare_antwort_bleibt_stehen_und_sperrt(self):
        a = self.ls()
        self.label.side_effect = dhl.DhlFehler("DHL nicht erreichbar oder unlesbare Antwort: timed out")
        self.assertContains(self.dhl(a), "Unklar, ob DHL das Label angelegt hat")
        self.assertEqual(a.versendungen.get().kauf_status, Versand.UNKLAR)
        self.assertNotIn(a, vl.zu_versenden(self.m))
        self.assertContains(self.dhl(a, zweites="1"), "ist unklar")  # auch bestätigt kein zweiter Kauf
        self.assertEqual(self.label.call_count, 1)

    def test_ablehnung_loescht_den_eintrag(self):
        a = self.ls()
        self.label.side_effect = dhl.DhlFehler("DHL meldet 400: Anschrift ungültig")
        self.assertContains(self.dhl(a), "Anschrift ungültig")
        self.assertFalse(a.versendungen.exists())

    def test_zweites_paket_nur_mit_rueckfrage(self):
        a = self.ls()
        self.assertNotContains(self.seite(a), 'name="zweites"')
        self.dhl(a)
        self.assertContains(self.seite(a), 'name="zweites"')
        self.assertContains(self.seite(a), "Wirklich ein zweites Paket")
        self.assertContains(self.dhl(a), "schon eine Sendung")  # veraltete Seite ohne Bestätigung
        self.assertEqual(self.label.call_count, 1)
        self.dhl(a, zweites="1")
        self.assertEqual((self.label.call_count, a.versendungen.count()), (2, 2))

    def test_rechnung_nach_versendetem_lieferschein(self):
        a = self.ls()
        self.dhl(a)
        re = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.kunde,
                                  versandanschrift=a.versandanschrift)
        re.lieferscheine.add(a)
        self.assertContains(self.dhl(re), "schon eine Sendung")
        self.assertEqual(self.label.call_count, 1)


class PackenTest(Basis):
    def test_sollmengen_und_codes(self):
        b = self.ls(menge=3)
        Beleg.objects.filter(pk=b.pk).update(abgeschlossen=False)  # zweite Position: Leistung, gehört nicht ins Paket
        b.refresh_from_db()
        Position.objects.create(beleg=b, typ="L", bezeichnung="Montage", menge=1, einzelpreis=Decimal("10"))
        Beleg.objects.filter(pk=b.pk).update(abgeschlossen=True)
        antwort = self.client.get(reverse("verkauf:packen", args=[b.pk]))
        liste = antwort.context["positionen"]
        self.assertEqual([(p["nummer"], p["menge"]) for p in liste], [("SSD1", 3.0)])
        for code in ("SSD1", "0401234567890", "MZ-1T"):
            self.assertIn(code, liste[0]["codes"])
        self.assertContains(antwort, "data-scan")
        self.assertFalse(Versand.objects.exists())

    def test_nur_abgeschlossen(self):
        b = self.ls(abgeschlossen=False)
        self.assertRedirects(self.client.get(reverse("verkauf:packen", args=[b.pk])), reverse("verkauf:beleg", args=[b.pk]),
                             fetch_redirect_response=False)

    def test_fremder_mandant(self):
        b = self.ls(mandant=self.anderer)
        self.assertEqual(self.client.get(reverse("verkauf:packen", args=[b.pk])).status_code, 404)
