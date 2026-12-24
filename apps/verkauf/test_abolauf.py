"""Sammellauf „Fällige Abo-Bestellungen abrechnen“: normaler Belegweg je Bestellung, Fachregeln gelten."""
from datetime import date
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.lager.models import Bewegungsart, bestand
from apps.lager.services import buche_manuell
from apps.stammdaten.models import Artikel, Kunde, Steuersatz, Zahlungsbedingung

from . import abolauf
from .mail import MailFehler
from .models import Abo, AboPosition, Beleg, Belegart


@override_settings(SECURE_SSL_REDIRECT=False, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class AbolaufTest(TestCase):
    def setUp(self):
        patch = mock.patch("apps.verkauf.mail.verbindung", return_value=None)
        self.verbindung = patch.start()
        self.addCleanup(patch.stop)
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", absender_email="info@okay.test")
        self.kunde = Kunde.objects.create(nummer="1", name1="Abo GmbH", email="a@example.test")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.ware = Artikel.objects.create(nummer="TONER", bezeichnung="Toner", steuersatz=st, vk1=Decimal("50"))
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def bestellung(self, artikel=None, menge="1", mandant=None):
        abo = Abo.objects.create(mandant=mandant or self.m, kunde=self.kunde, bezeichnung="Wartung", monate=1,
                                 naechster_termin=date(2026, 11, 1))
        AboPosition.objects.create(abo=abo, artikel=artikel, bezeichnung="Posten", menge=Decimal(menge), einzelpreis=Decimal("50"))
        return abo.rechnung_erzeugen(date(2026, 11, 1))

    def post(self, *belege, **daten):
        return self.client.post(reverse("verkauf:abos_abrechnen"), {"auswahl": [b.pk for b in belege], **daten}, follow=True)

    def test_lieferschein_dann_rechnung_mit_mail(self):
        buche_manuell(self.m, self.ware, Bewegungsart.WARENEINGANG, Decimal("5"))
        b = self.bestellung(self.ware, "2")
        self.assertContains(self.client.get(reverse("verkauf:abos")), "Fällige Abo-Bestellungen abrechnen")
        antwort = self.post(b, mail="1")
        self.assertContains(antwort, "1 Rechnung(en) erstellt, 0 übersprungen")
        ls = Beleg.objects.get(art=Belegart.LIEFERSCHEIN)
        re = Beleg.objects.get(art=Belegart.RECHNUNG)
        self.assertTrue(ls.abgeschlossen and re.abgeschlossen and re.nummer)
        self.assertEqual(re.abo_id, b.abo_id)
        self.assertEqual(bestand(self.m, self.ware), Decimal("3"))  # nur einmal abgebucht
        self.assertEqual([m.to for m in mail.outbox], [["a@example.test"]])
        self.assertEqual(abolauf.kandidaten(self.m), [])
        self.post(b, mail="1")  # zweiter Klick: nichts doppelt
        self.assertEqual(Beleg.objects.filter(art=Belegart.RECHNUNG).count(), 1)

    def test_fehlender_bestand_ueberspringt_nur_diese_bestellung(self):
        knapp = self.bestellung(self.ware, "2")
        dienst = self.bestellung()
        zeilen = {z["beleg"].pk: z["hinweis"] for z in abolauf.kandidaten(self.m)}
        self.assertIn("Nicht lieferbar", zeilen[knapp.pk])
        self.assertEqual(zeilen[dienst.pk], "")
        antwort = self.post(knapp, dienst)
        self.assertContains(antwort, "1 Rechnung(en) erstellt, 1 übersprungen")
        self.assertContains(antwort, "Nicht lieferbar")
        knapp.refresh_from_db()
        self.assertEqual((knapp.art, knapp.abgeschlossen, len(knapp.offene_mengen())), (Belegart.AUFTRAG, False, 1))
        self.assertEqual(Beleg.objects.filter(art__in=(Belegart.LIEFERSCHEIN, Belegart.RECHNUNG)).count(), 2)
        self.assertEqual(len(mail.outbox), 0)  # ohne Haken keine Mail

    def test_fehler_beim_abschluss_rollt_die_bestellung_zurueck(self):
        b = self.bestellung()
        with mock.patch.object(Beleg, "folge_pruefen", side_effect=[None, ValueError("Rechnung geht nicht")]):
            with self.assertRaises(ValueError):
                abolauf.abrechnen(b)
        self.assertEqual(Beleg.objects.count(), 1)
        self.assertEqual(len(b.offene_mengen()), 1)

    def test_offener_lieferschein_wird_berechnet(self):
        ls = self.bestellung().folgebeleg_erzeugen()
        ls.abschliessen()
        self.assertEqual([z["beleg"].pk for z in abolauf.kandidaten(self.m)], [ls.pk])
        self.post(ls)
        self.assertEqual(Beleg.objects.filter(art=Belegart.RECHNUNG, abgeschlossen=True).count(), 1)

    def test_mailfehler_laesst_die_rechnung_stehen(self):
        b = self.bestellung()
        self.verbindung.side_effect = MailFehler("kein Server")
        antwort = self.post(b, mail="1")
        self.assertContains(antwort, "kein Server")
        self.assertTrue(Beleg.objects.get(art=Belegart.RECHNUNG).abgeschlossen)

    def test_hoechstens_15_mails(self):
        belege = [self.bestellung() for _ in range(16)]
        antwort = self.post(*belege, mail="1")
        self.assertEqual(len(mail.outbox), 15)
        self.assertEqual(Beleg.objects.filter(art=Belegart.RECHNUNG).count(), 16)
        self.assertContains(antwort, "Höchstens 15 Mails je Lauf")

    def test_zeitlimit_setzt_sich_fort_und_neuladen_rechnet_nichts(self):
        belege = [self.bestellung(), self.bestellung()]
        with mock.patch.object(abolauf, "ABSCHNITT", 0):
            antwort = self.post(*belege)
            self.assertContains(antwort, "Noch 1 offen")
            self.assertEqual(antwort.redirect_chain[-1][0], reverse("verkauf:abos_ergebnis"))
            antwort = self.client.post(reverse("verkauf:abos_weiter"), follow=True)
        self.assertContains(antwort, "2 Rechnung(en) erstellt, 0 übersprungen")
        self.client.get(reverse("verkauf:abos_ergebnis"))
        self.assertEqual(Beleg.objects.filter(art=Belegart.RECHNUNG).count(), 2)

    def test_nicht_gemailte_rechnung_steht_auf_der_abo_seite(self):
        self.post(self.bestellung())  # ohne Mail
        re = Beleg.objects.get(art=Belegart.RECHNUNG)
        self.assertEqual(abolauf.nicht_gemailt(self.m), [re])
        self.assertContains(self.client.get(reverse("verkauf:abos")), "noch nicht gemailt")
        self.client.post(reverse("verkauf:belege_mailen"), {"auswahl": [re.pk]})
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(abolauf.nicht_gemailt(self.m), [])
        self.assertNotContains(self.client.get(reverse("verkauf:abos")), "noch nicht gemailt")

    def esd_bestellungen(self, anzahl):
        from apps.esd import services as esd
        st = self.ware.steuersatz
        win = Artikel.objects.create(nummer="WIN", bezeichnung="Windows", steuersatz=st, esd_key=True)
        buche_manuell(self.m, win, Bewegungsart.WARENEINGANG, Decimal(anzahl))
        esd.importieren(self.m, win, "\n".join(f"KEY-{i}" for i in range(anzahl)))
        zb = Zahlungsbedingung.objects.create(bezeichnung="14 Tage", tage_netto=14)
        Kunde.objects.filter(pk=self.kunde.pk).update(zahlungsbedingung=zb)
        self.kunde.refresh_from_db()
        return [self.bestellung(win) for _ in range(anzahl)]

    def test_esd_mails_zaehlen_mit_und_stoppen_an_der_grenze(self):
        belege = self.esd_bestellungen(3)
        # on_commit sofort ausführen: im TestCase wird nie wirklich committet
        with mock.patch("apps.esd.versand.transaction") as t, mock.patch.object(abolauf, "SAMMELVERSAND_MAX", 2):
            t.on_commit.side_effect = lambda aufruf, **kw: aufruf()
            antwort = self.post(*belege, mail="1")
        self.assertEqual(Beleg.objects.filter(art=Belegart.RECHNUNG).count(), 3)
        self.assertEqual(len(mail.outbox), 2)  # ESD-Keys und Rechnung zur ersten Bestellung, danach nichts mehr
        self.assertContains(antwort, "ESD-Keys von Hand senden", count=2)

    def test_abrechnen_ohne_automatik_sendet_keine_keys(self):
        (beleg,) = self.esd_bestellungen(1)
        with mock.patch("apps.esd.versand.transaction") as t:
            abolauf.abrechnen(beleg, esd_automatik=False)
        t.on_commit.assert_not_called()

    def test_fremder_mandant(self):
        fremd = self.bestellung(mandant=Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel"))
        self.assertEqual(abolauf.kandidaten(self.m), [])
        self.post(fremd)
        self.assertEqual(Beleg.objects.count(), 1)
