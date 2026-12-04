"""Lieferschein zurück in die Bestellung (Entscheidung 04.12.2026, Variante A): nur ohne Lagerbuchung, Rechnung und Versand;
die Mengen gehen zurück in die Bestellung, der Lieferschein wird entfernt, seine Nummer bleibt im Verlauf."""
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.lager.models import Bewegungsart
from apps.lager.services import buche_manuell
from apps.stammdaten.models import Artikel, Kunde, Steuersatz

from . import uebernahme
from .models import Beleg, Belegart, BelegUebernahme, Position


@override_settings(SECURE_SSL_REDIRECT=False)
class LieferscheinZurueckTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.kunde = Kunde.objects.create(nummer="1", name1="Kunde GmbH")
        self.st = Steuersatz.objects.create(bezeichnung="19", prozent=D("19"))
        self.leistung = Artikel.objects.create(nummer="L1", typ="L", bezeichnung="Fahrzeugwerbung", steuersatz=self.st, vk1=D("10"))
        user = get_user_model().objects.create_user("t", password="x" * 14)
        self.client.force_login(user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.ab = Beleg.objects.create(mandant=self.m, art=Belegart.AUFTRAG, kunde=self.kunde)
        self.pos = Position.objects.create(beleg=self.ab, artikel=self.leistung, typ="L", bezeichnung="Fahrzeugwerbung",
                                           menge=D("4"), einzelpreis=D("10"), steuer_prozent=D("19"))
        self.ab.berechne()

    def lieferschein(self, mengen=None):
        ls = Beleg.objects.create(mandant=self.m, art=Belegart.LIEFERSCHEIN, kunde=self.kunde, vorgaenger=self.ab)
        ls.uebernahmen_neu = uebernahme.menge_verschieben(self.ab, ls, mengen or {self.pos.pk: D("4")})
        ls.berechne()
        ls.abschliessen()
        ls.refresh_from_db()
        return ls

    def zurueck(self, ls):
        return self.client.post(reverse("verkauf:beleg_zurueck_in_bestellung", args=[ls.pk]))

    def test_mengen_zurueck_lieferschein_weg_nummer_im_verlauf(self):
        ls = self.lieferschein()
        nummer = ls.nummer
        self.ab.refresh_from_db()
        self.assertTrue(self.ab.abgeschlossen and self.ab.automatisch_erledigt)  # leer: vom Programm erledigt
        self.assertFalse(self.ab.positionen.exists())  # volle Menge umgehängt
        r = self.client.get(reverse("verkauf:beleg", args=[ls.pk]))
        self.assertContains(r, "Zurück in die Bestellung")
        r = self.zurueck(ls)
        self.assertRedirects(r, reverse("verkauf:beleg", args=[self.ab.pk]), fetch_redirect_response=False)
        self.assertFalse(Beleg.objects.filter(pk=ls.pk).exists())
        self.ab.refresh_from_db()
        self.assertEqual(self.ab.positionen.get().menge, D("4"))
        self.assertFalse(self.ab.abgeschlossen)  # wieder offen
        self.assertEqual(self.ab.summe_netto, D("40.00"))
        texte = [e.text for e in BelegUebernahme.objects.filter(quelle=self.ab)]
        self.assertTrue(any(f"Lieferschein {nummer} (zurückgenommen)" in t for t in texte), texte)
        r = self.client.get(reverse("verkauf:beleg", args=[self.ab.pk]))
        self.assertContains(r, f"Lieferschein {nummer} (zurückgenommen)")
        # neuer Lieferschein mit richtiger Menge geht wieder
        ls2 = self.lieferschein({self.ab.positionen.get().pk: D("3")})
        self.assertEqual(ls2.positionen.get().menge, D("3"))
        self.assertNotEqual(ls2.nummer, nummer)  # Nummer wird nicht neu vergeben

    def test_zusatzposition_kommt_mit(self):
        ls = self.lieferschein()
        Position.objects.bulk_create([Position(beleg=ls, typ="L", artikel=self.leistung, bezeichnung="Extra", menge=D("1"),
                                               einzelpreis=D("5"), steuer_prozent=D("19"), pos=2)])  # im Entwurf ergänzt
        self.zurueck(ls)
        self.assertEqual(sorted(self.ab.positionen.values_list("bezeichnung", "menge")),
                         [("Extra", D("1.000")), ("Fahrzeugwerbung", D("4.000"))])

    def test_hindernisse(self):
        lager = Artikel.objects.create(nummer="A1", bezeichnung="Maus", steuersatz=self.st, vk1=D("10"))
        buche_manuell(self.m, lager, Bewegungsart.WARENEINGANG, D("5"))
        ab = Beleg.objects.create(mandant=self.m, art=Belegart.AUFTRAG, kunde=self.kunde)
        p = Position.objects.create(beleg=ab, artikel=lager, bezeichnung="Maus", menge=D("2"), einzelpreis=D("10"), steuer_prozent=D("19"))
        ab.berechne()
        ls = Beleg.objects.create(mandant=self.m, art=Belegart.LIEFERSCHEIN, kunde=self.kunde, vorgaenger=ab)
        ls.uebernahmen_neu = uebernahme.menge_verschieben(ab, ls, {p.pk: D("2")})
        ls.berechne()
        ls.abschliessen()
        self.assertIn("Lagerbuchungen", ls.zurueck_in_bestellung_hindernis())
        r = self.zurueck(ls)
        self.assertTrue(Beleg.objects.filter(pk=ls.pk).exists())
        # ohne Bestellung
        frei = Beleg.objects.create(mandant=self.m, art=Belegart.LIEFERSCHEIN, kunde=self.kunde)
        Position.objects.create(beleg=frei, artikel=self.leistung, typ="L", bezeichnung="X", menge=D("1"), einzelpreis=D("1"), steuer_prozent=D("19"))
        frei.berechne()
        frei.abschliessen()
        self.assertIn("nicht aus einer Bestellung", frei.zurueck_in_bestellung_hindernis())
        # schon abgerechnet
        ls_l = self.lieferschein()
        re = Beleg.objects.create(mandant=self.m, art=Belegart.RECHNUNG, kunde=self.kunde)
        re.lieferscheine.add(ls_l)
        self.assertIn("Rechnung", ls_l.zurueck_in_bestellung_hindernis())
        r = self.client.get(reverse("verkauf:beleg", args=[ls_l.pk]))
        self.assertContains(r, "disabled title=\"Der Lieferschein ist schon in einer Rechnung")
