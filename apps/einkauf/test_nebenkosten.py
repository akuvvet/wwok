"""Nebenkosten im Wareneingang: Kalkulations-EK als eigentlicher EK, Abgleich zur Rechnung, Lieferanten-Suchfeld."""
from datetime import date
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.lager.models import bestand
from apps.stammdaten.models import Artikel, ArtikelMandant, Kunde, Lieferant, Steuersatz
from apps.verkauf.models import Beleg, Belegart

from . import services
from .models import Lieferantenrechnung


@override_settings(SECURE_SSL_REDIRECT=False)
class NebenkostenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.lf = Lieferant.objects.create(nummer="L1", name1="API GmbH", kurzname="API")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=D("19"))
        self.a = Artikel.objects.create(nummer="A1", bezeichnung="Maus", steuersatz=st)
        self.b = Artikel.objects.create(nummer="B1", bezeichnung="Monitor", steuersatz=st)
        self.user = get_user_model().objects.create_user("t", password="x" * 14, is_staff=True)
        self.client.force_login(self.user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def we(self, *zeilen, versand="0", versicherung="0", verpackung="0"):
        we = services.wareneingang_anlegen(self.m, self.lf)
        for artikel, menge, ek in zeilen:
            services.wareneingang_erfassen(we, artikel, D(menge), D(ek))
        we.versandkosten, we.versicherung, we.verpackung = D(versand), D(versicherung), D(verpackung)
        we.save()
        return we

    def test_verteilung_nach_warenwert(self):
        we = self.we((self.a, "10", "10"), (self.b, "1", "100"), versand="15", versicherung="3", verpackung="2")  # 200 € Ware + 20 €
        self.assertEqual(we.nebenkosten, D("20"))
        kalk = we.kalkulation()
        ek = {p.artikel: kalk[p.pk] for p in we.positionen.all()}
        self.assertEqual((ek[self.a], ek[self.b]), (D("11.0000"), D("110.0000")))  # je 10 % Aufschlag
        services.wareneingang_buchen(we)
        self.assertEqual(sum(p.kalk_ek * p.menge for p in we.positionen.all()), D("220.0000"))

    def test_kalkulations_ek_an_der_position_artikel_ek_bleibt_letzter_ek_ist_lieferantenpreis(self):
        we = self.we((self.a, "10", "10"), versand="10")
        services.wareneingang_buchen(we)
        self.a.refresh_from_db()
        self.assertEqual(we.positionen.get().kalk_ek, D("11.0000"))
        self.assertIsNone(self.a.durchschnitts_ek)  # maßgebend ist der Import-EK, der Wareneingang ändert ihn nicht
        self.assertIsNone(self.a.ek_errechnet)
        self.assertEqual(ArtikelMandant.objects.get(artikel=self.a, mandant=self.m).letzter_ek, D("10.0000"))
        self.assertEqual(services.ek_vorschlag(self.m, self.lf, self.a)[0], D("10.0000"))  # nächste Bestellung ohne Versand
        services.wareneingang_buchen(self.we((self.a, "10", "20")), bestaetigt=True)  # Preissprung: Rückfrage bestätigt
        self.a.refresh_from_db()
        self.assertIsNone(self.a.durchschnitts_ek)
        self.assertEqual(bestand(self.m, self.a), D("20"))

    def test_anderer_mandant_bekommt_lieferantenpreis_ohne_fremde_nebenkosten(self):
        services.wareneingang_buchen(self.we((self.a, "10", "10"), versand="10"))
        zone = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.assertEqual(services.ek_vorschlag(zone, self.lf, self.a)[0], D("10.0000"))
        self.assertEqual(services.ek_vorschlag(zone, self.lf, self.b)[0], D("0"))

    def test_veralteter_tab_setzt_gebucht_nicht_zurueck(self):
        we = self.we((self.a, "2", "10"))
        url = reverse("einkauf:wareneingang_buchen", args=[we.pk])
        self.client.post(url, {"versandkosten": "0"})
        self.client.post(url, {"aktion": "kosten", "versandkosten": "5"})  # zweiter Tab mit altem Stand
        we.refresh_from_db()
        self.assertEqual((we.gebucht, we.versandkosten), (True, D("0.00")))
        self.assertEqual(bestand(self.m, self.a), D("2"))

    def test_rechnungsmaske_zeigt_wareneingang_mit_nebenkosten(self):
        we = self.we((self.a, "10", "10"), versand="10")
        services.wareneingang_buchen(we)
        r = services.rechnung_erfassen(self.m, self.lf, "R-9", date.today(), D("110"), D("130.90"))
        self.assertContains(self.client.get(reverse("einkauf:rechnung", args=[r.pk])), "110,00")

    def test_ohne_nebenkosten_aendert_sich_nichts_und_ohne_warenwert_nach_menge(self):
        we = self.we((self.a, "3", "7.1234"))  # EK im Wareneingang hat 2 Stellen
        self.assertEqual(list(we.kalkulation().values()), [D("7.1200")])
        kostenlos = self.we((self.a, "2", "0"), (self.b, "3", "0"), versand="10")
        self.assertEqual(set(kostenlos.kalkulation().values()), {D("2.0000")})

    def test_rechnungsabgleich_rechnet_nebenkosten_mit(self):
        we = self.we((self.a, "10", "10"), versand="10")
        services.wareneingang_buchen(we)
        r = services.rechnung_erfassen(self.m, self.lf, "R-1", date.today(), D("110"), D("130.90"), wareneingaenge=[we])
        a = r.abgleich()
        self.assertEqual((a["wareneingang_netto"], a["ok"]), (D("110.00"), True))
        r2 = services.rechnung_erfassen(self.m, self.lf, "R-2", date.today(), D("100"), D("119"))
        we2 = self.we((self.a, "10", "10"), versand="10")
        services.wareneingang_buchen(we2)
        r2.wareneingaenge.add(we2)
        self.assertEqual(r2.abgleich()["differenz"], D("-10.00"))

    def test_nebenkosten_auf_eigener_rechnung_zaehlen_nur_im_ek(self):
        we = self.we((self.a, "10", "10"), versand="10")
        url = reverse("einkauf:wareneingang_buchen", args=[we.pk])
        self.client.post(url, {"aktion": "kosten", "versandkosten": "10", "nebenkosten_extern": "on"})
        we.refresh_from_db()
        self.assertEqual((we.nebenkosten_extern, we.rechnungswert, we.gesamt_netto), (True, D("100.00"), D("110.00")))
        self.client.post(url, {"versandkosten": "10", "nebenkosten_extern": "on"})
        self.assertEqual(we.positionen.get().kalk_ek, D("11.0000"))  # Kalkulations-EK enthält die Spedition
        r = services.rechnung_erfassen(self.m, self.lf, "R-1", date.today(), D("100"), D("119"), wareneingaenge=[we])
        self.assertTrue(r.abgleich()["ok"])  # Warenrechnung passt ohne Speditionskosten

    def test_maske_speichern_buchen_und_danach_gesperrt(self):
        we = self.we((self.a, "10", "10"))
        url = reverse("einkauf:wareneingang_buchen", args=[we.pk])
        seite = reverse("einkauf:wareneingang", args=[we.pk])
        self.client.post(url, {"aktion": "kosten", "versandkosten": "7,50", "versicherung": "1,50", "verpackung": "1"})
        we.refresh_from_db()
        self.assertEqual((we.nebenkosten, we.gebucht), (D("10.00"), False))
        self.assertContains(self.client.get(seite), "Kalkulations-EK")
        r = self.client.post(url, {"versandkosten": "-1"}, follow=True)
        self.assertContains(r, "dürfen nicht negativ")
        self.assertEqual(self.client.post(url, {"versandkosten": "abc"}).status_code, 302)
        self.assertEqual(self.client.post(url, {"versandkosten": "NaN"}).status_code, 302)
        we.refresh_from_db()
        self.assertFalse(we.gebucht)
        self.client.post(url, {"versandkosten": "10", "versicherung": "0", "verpackung": "0"})
        we.refresh_from_db()
        self.assertTrue(we.gebucht)
        self.assertContains(self.client.get(seite), "Kalk. 11")
        self.client.post(url, {"versandkosten": "99"})  # nach dem Buchen unveränderlich
        we.refresh_from_db()
        self.assertEqual(we.versandkosten, D("10.00"))
        self.assertEqual(we.positionen.get().kalk_ek, D("11.0000"))
        self.assertIsNone(self.a.__class__.objects.get(pk=self.a.pk).durchschnitts_ek)
        self.assertEqual(bestand(self.m, self.a), D("10"))

    def test_lieferantenrechnung_mit_suchfeld(self):
        seite = self.client.get(reverse("einkauf:rechnungen"))
        self.assertContains(seite, 'list="lieferantenliste"')
        self.assertContains(seite, f'data-pk="{self.lf.pk}"')
        self.assertContains(seite, "API – API GmbH (L1)")
        url = reverse("einkauf:rechnung_neu")
        daten = {"rechnungsnummer": "R-1", "brutto": "119", "netto": "100", "datum": date.today().isoformat()}
        for lieferant in ("", "abc", "999999"):
            r = self.client.post(url, {**daten, "lieferant": lieferant}, follow=True)
            self.assertContains(r, "Lieferant nicht eindeutig – bitte aus der Liste wählen.")
        self.assertFalse(Lieferantenrechnung.objects.exists())
        self.client.post(url, {**daten, "lieferant": self.lf.pk})
        self.assertEqual(Lieferantenrechnung.objects.get().lieferant, self.lf)

    def test_lieferant_getippt_und_eingaben_bleiben_nach_fehler(self):
        """Wunsch 20.11.2026: Rechnung ging verloren, weil der Lieferant nur getippt (nicht aus der Liste gewählt) war."""
        url = reverse("einkauf:rechnung_neu")
        heute = date.today().isoformat()
        r = self.client.post(url, {"lieferant": "", "lieferant_text": "api", "rechnungsnummer": "R-7", "brutto": "119",
                                   "netto": "100", "datum": heute})
        self.assertEqual(Lieferantenrechnung.objects.get().lieferant, self.lf)  # „api“ trifft genau einen Lieferanten
        # Fehler (doppelte Nummer): Meldung am Formular, alle Eingaben bleiben stehen – einmalig
        r = self.client.post(url, {"lieferant": self.lf.pk, "lieferant_text": "API – API GmbH (L1)", "rechnungsnummer": "R-7",
                                   "brutto": "59,50", "netto": "50", "datum": heute, "wareneingang": ["12"],
                                   "zurueck": reverse("finanzen:op_lieferanten")})
        self.assertRedirects(r, reverse("finanzen:op_lieferanten") + "#rechnung-erfassen", fetch_redirect_response=False)
        seite = self.client.get(reverse("finanzen:op_lieferanten"))
        self.assertContains(seite, "Nicht gespeichert: Die Rechnung R-7 von API GmbH ist bereits erfasst.")
        for wert in ('value="59,50"', 'value="R-7"', 'value="API – API GmbH (L1)"', 'id="re-we-vorwahl" value="12"'):
            self.assertContains(seite, wert)
        self.assertNotContains(self.client.get(reverse("finanzen:op_lieferanten")), "Nicht gespeichert")
        self.assertRedirects(self.client.post(url, {"zurueck": "//boese.test/"}), reverse("einkauf:rechnungen") + "#rechnung-erfassen",
                             fetch_redirect_response=False)


@override_settings(SECURE_SSL_REDIRECT=False)
class KopfUndKundenmenueTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.kunde = Kunde.objects.create(nummer="1", name1="Muster GmbH")
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14))

    def wahl(self):
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def test_mandant_ersetzt_wwok_im_kopf(self):
        start = reverse("verkauf:start")
        r = self.client.get(start)
        self.assertContains(r, "<strong>WaWOK</strong>")
        self.assertContains(r, "Kein Mandant gewählt")
        self.wahl()
        r = self.client.get(start)
        self.assertNotContains(r, "<strong>WaWOK</strong>")
        self.assertContains(r, 'class="firma"')
        self.assertContains(r, 'title="OKAY Computer – Mandant wechseln">OKAY')

    def test_neuer_beleg_unter_der_kundenadresse_ohne_untermenue(self):
        """Wunsch des Nutzers 19.11.2026: wie beim Lieferanten stehen + Angebot / + Bestellung unter der Adresse des Kunden,
        die Seitenleiste hat kein Untermenü „Neuer Beleg für …“ mehr (auch nicht im Beleg)."""
        self.wahl()
        r = self.client.get(reverse("verkauf:start"))
        self.assertContains(r, "<span>Kunde</span>")
        self.assertNotContains(r, "erst Kunde wählen")  # Hinweistext entfällt (Wunsch des Nutzers)
        self.assertNotContains(r, 'class="untermenue"')
        r = self.client.get(reverse("verkauf:kunde", args=[self.kunde.pk]))
        self.assertNotContains(r, "Neuen Beleg anlegen")  # Karte entfällt
        self.assertNotContains(r, "Neuer Beleg für")
        self.assertNotContains(r, 'class="untermenue"')
        self.assertContains(r, 'action="%s"' % reverse("verkauf:beleg_neu", args=[self.kunde.pk]), count=1)
        self.assertContains(r, 'name="art" value="AN" type="submit"')
        self.assertContains(r, '+ Angebot</button>')
        self.assertContains(r, '+ Bestellung</button>')
        self.assertNotContains(r, 'name="art" value="LS"')
        b = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=self.kunde)
        self.assertNotContains(self.client.get(reverse("verkauf:beleg", args=[b.pk])), "Neuer Beleg für")
        self.kunde.gesperrt = True
        self.kunde.save()
        r = self.client.get(reverse("verkauf:kunde", args=[self.kunde.pk]))
        self.assertContains(r, "Kunde ist gesperrt")
        self.assertNotContains(r, "+ Angebot</button>")
