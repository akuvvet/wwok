"""Bestellentwürfe abschließen und mailen, Zahlungsavis an alle Lieferanten eines SEPA-Laufs (Wunsch des Inhabers 24.12.2026)."""
from datetime import timedelta
from decimal import Decimal as D
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, Lieferant, Steuersatz
from apps.verkauf.mail import SAMMELVERSAND_MAX, MailFehler
from apps.verkauf.models import MailVersand

from . import services
from .models import BestellStatus, Bestellung, Lieferantenrechnung


@override_settings(SECURE_SSL_REDIRECT=False)
class Basis(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer", smtp_host="smtp.example.test",
                                        absender_email="einkauf@okay.test", iban="DE89370400440532013000")
        self.m2 = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.heute = timezone.localdate()
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.maus = Artikel.objects.create(typ="A", nummer="1001", bezeichnung="Maus",
                                      steuersatz=Steuersatz.objects.get_or_create(prozent=D("19"), defaults={"bezeichnung": "19"})[0])

    def lieferant(self, nummer, email=None):
        return Lieferant.objects.create(nummer=nummer, name1=f"Lieferant {nummer}", iban="DE02120300000000202051",
                                        email=f"info@{nummer.lower()}.test" if email is None else email)

    def senden(self, url, daten):
        with mock.patch("apps.verkauf.mail.verbindung", return_value=None):
            return self.client.post(url, daten, follow=True)


class BestellungenTest(Basis):
    def entwurf(self, lieferant, mandant=None):
        b = services.bestellung_anlegen(mandant or self.m, lieferant)
        services.bestellposition(b, self.maus, D("2"), D("5"))
        return b

    def abschicken(self, *bestellungen):
        return self.senden(reverse("einkauf:bestellentwuerfe_senden"), {"auswahl": [b.pk for b in bestellungen]})

    def status(self, b):
        return Bestellung.objects.get(pk=b.pk).status

    def test_uebersicht_je_lieferant_mit_summe_nur_eigener_mandant(self):
        l1, l2 = self.lieferant("L1"), self.lieferant("L2", "")
        b1, b2, b3 = self.entwurf(l1), self.entwurf(l1), self.entwurf(l2)
        self.entwurf(l1, self.m2)
        r = self.client.get(reverse("einkauf:bestellentwuerfe"))
        g1, g2 = r.context["gruppen"]
        self.assertEqual(([b.pk for b in g1["bestellungen"]], g1["summe"]), ([b1.pk, b2.pk], D("20")))
        self.assertEqual([b.pk for b in g2["bestellungen"]], [b3.pk])
        self.assertContains(r, "noch zu senden")
        neu = self.client.get(reverse("einkauf:bestellentwuerfe"), {"neu": str(b3.pk)})
        self.assertEqual(len(neu.context["gruppen"]), 1)

    def test_vorschlag_fuehrt_in_die_uebersicht(self):
        from apps.stammdaten.models import ArtikelLieferant
        lf = self.lieferant("L1")
        ArtikelLieferant.objects.create(artikel=self.maus, lieferant=lf, ek=D("5"))
        r = self.client.post(reverse("einkauf:vorschlag"), {"auswahl": [self.maus.pk], f"menge_{self.maus.pk}": "1"})
        self.assertRedirects(r, f"{reverse('einkauf:bestellentwuerfe')}?neu={Bestellung.objects.get().pk}")

    def test_senden_mit_und_ohne_adresse(self):
        mit, ohne = self.entwurf(self.lieferant("L1")), self.entwurf(self.lieferant("L2", ""))
        r = self.abschicken(mit, ohne)
        self.assertEqual({e["bestellung"].pk: e["stand"] for e in r.context["ergebnis"]},
                         {mit.pk: "gesendet", ohne.pk: "ohne_adresse"})
        self.assertEqual((self.status(mit), self.status(ohne)), (BestellStatus.BESTELLT, BestellStatus.ENTWURF))
        (nachricht,) = mail.outbox
        self.assertEqual((nachricht.to, nachricht.attachments[0][0]), (["info@l1.test"], f"{mit.nummer}.pdf"))
        self.assertTrue(MailVersand.objects.filter(mandant=self.m, bezug=mit.nummer, erfolgreich=True).exists())
        self.assertContains(r, "Als bestellt markieren")
        self.abschicken(mit)  # nicht doppelt
        self.assertEqual(len(mail.outbox), 1)

    def test_vorlaeufige_bekommt_nummer(self):
        lf = self.lieferant("L1", "")
        b = services.bestellung_anlegen(self.m, lf, vorlaeufig=True)
        services.bestellposition(b, self.maus, D("1"), D("5"))
        self.abschicken(b)
        b.refresh_from_db()
        self.assertEqual((b.vorlaeufig, bool(b.nummer)), (False, True))

    def test_fremder_mandant_und_leere_auswahl(self):
        fremd = self.entwurf(self.lieferant("L1"), self.m2)
        self.assertEqual(self.abschicken(fremd).context["ergebnis"], [])
        self.assertEqual(self.status(fremd), BestellStatus.ENTWURF)
        self.assertContains(self.abschicken(), "Keine Bestellung ausgewählt")
        self.assertEqual(mail.outbox, [])

    def test_hoechstzahl_je_lauf(self):
        lf = self.lieferant("L1")
        alle = [self.entwurf(lf) for _ in range(SAMMELVERSAND_MAX + 2)]
        r = self.abschicken(*alle)
        self.assertEqual((len(mail.outbox), r.context["gesendet"], r.context["rest"]), (SAMMELVERSAND_MAX, SAMMELVERSAND_MAX, 2))
        self.assertEqual(Bestellung.objects.filter(status=BestellStatus.ENTWURF).count(), 2)

    def test_zeitlimit_laesst_die_bestellung_unberuehrt(self):
        b = self.entwurf(self.lieferant("L1"))
        with mock.patch("apps.kern.zeitlimit.MAIL_ZEITLIMIT", 0):
            r = self.abschicken(b)
        self.assertEqual((r.context["rest"], r.context["ergebnis"][0]["meldung"]), (1, "Noch offen – bitte erneut senden."))
        self.assertEqual((mail.outbox, self.status(b)), ([], BestellStatus.ENTWURF))

    def test_mailfehler_bleibt_entwurf_und_protokolliert(self):
        a, b = self.entwurf(self.lieferant("L1")), self.entwurf(self.lieferant("L2"))
        Mandant.objects.filter(pk=self.m.pk).update(smtp_host="")  # Versand nicht eingerichtet
        r = self.client.post(reverse("einkauf:bestellentwuerfe_senden"), {"auswahl": [a.pk, b.pk]})
        self.assertEqual([e["stand"] for e in r.context["ergebnis"]], ["fehler", "fehler"])
        self.assertEqual((self.status(a), self.status(b)), (BestellStatus.ENTWURF, BestellStatus.ENTWURF))
        self.assertEqual(MailVersand.objects.filter(erfolgreich=False).count(), 2)

    def test_nur_per_post(self):
        self.assertEqual(self.client.get(reverse("einkauf:bestellentwuerfe_senden")).status_code, 405)


class AvisAlleTest(Basis):
    def sepa(self, *lieferanten):
        rechnungen = [services.rechnung_erfassen(self.m, lf, f"R-{lf.nummer}", self.heute, D("100"), D("119"))
                      for lf in lieferanten]
        antwort = self.client.post(reverse("einkauf:sepa"), {"auswahl": [r.pk for r in rechnungen],
                                                             "ausfuehrung": (self.heute + timedelta(days=1)).isoformat()})
        self.assertEqual(antwort["Content-Type"], "application/xml")

    def alle(self):
        return self.senden(reverse("einkauf:sepa_avis_alle"), {"weiter": reverse("einkauf:rechnungen")})

    def test_an_alle_ohne_adresse_uebersprungen_und_nicht_doppelt(self):
        self.sepa(self.lieferant("L1"), self.lieferant("L2"), self.lieferant("L3", ""))
        self.assertContains(self.client.get(reverse("einkauf:rechnungen")), "Avis an alle Lieferanten dieses Laufs senden")
        r = self.alle()
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["info@l1.test", "info@l2.test"])
        self.assertContains(r, "Ohne E-Mail-Adresse übersprungen: Lieferant L3")
        self.alle()
        self.assertEqual(len(mail.outbox), 2)

    def test_protokoll_zaehlt_auch_ohne_merker_in_der_sitzung(self):
        lf = self.lieferant("L1")
        self.sepa(lf)
        MailVersand.objects.create(mandant=self.m, bezug="Zahlungsavis L1", an="x@y.test", betreff="Avis", erfolgreich=True)
        self.assertContains(self.alle(), "schon gesendet")
        self.assertEqual(mail.outbox, [])
        self.assertTrue(self.client.get(reverse("einkauf:rechnungen")).context["sepa_avis"]["gruppen"][0]["gesendet"])

    def test_alter_avis_und_fremder_mandant_zaehlen_nicht(self):
        lf = self.lieferant("L1")
        alt = MailVersand.objects.create(mandant=self.m, bezug="Zahlungsavis L1", an="x@y.test", betreff="Avis", erfolgreich=True)
        MailVersand.objects.filter(pk=alt.pk).update(zeitpunkt=timezone.now() - timedelta(days=3))
        self.sepa(lf)
        MailVersand.objects.create(mandant=self.m2, bezug="Zahlungsavis L1", an="x@y.test", betreff="Avis", erfolgreich=True)
        self.alle()
        self.assertEqual(len(mail.outbox), 1)

    def test_hoechstzahl_und_zweiter_klick(self):
        self.sepa(*[self.lieferant(f"L{i:02}") for i in range(SAMMELVERSAND_MAX + 2)])
        self.assertContains(self.alle(), "noch offen Lieferant L15, Lieferant L16")
        self.assertEqual(len(mail.outbox), SAMMELVERSAND_MAX)
        self.alle()
        self.assertEqual(len(mail.outbox), SAMMELVERSAND_MAX + 2)

    def test_fehler_bei_einem_haelt_die_anderen_nicht_auf(self):
        self.sepa(self.lieferant("L1"), self.lieferant("L2"))
        from .sammelversand import senden_an as echt

        def senden_an(mandant, an, *args, **kwargs):
            if an == "info@l1.test":
                raise MailFehler("Postfach voll")
            return echt(mandant, an, *args, **kwargs)

        with mock.patch("apps.einkauf.sammelversand.senden_an", senden_an):
            r = self.alle()
        self.assertContains(r, "Postfach voll")
        self.assertEqual([m.to for m in mail.outbox], [["info@l2.test"]])

    def test_zeitlimit_meldet_die_offenen_lieferanten(self):
        self.sepa(self.lieferant("L1"))
        with mock.patch("apps.kern.zeitlimit.MAIL_ZEITLIMIT", 0):
            self.assertContains(self.alle(), "Offen: Lieferant L1.")
        self.assertEqual(mail.outbox, [])

    def test_ohne_lauf(self):
        self.assertContains(self.alle(), "Kein SEPA-Lauf")
        self.assertFalse(Lieferantenrechnung.objects.exists())
