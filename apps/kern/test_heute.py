from datetime import timedelta
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.einkauf import services as einkauf
from apps.einkauf.models import BestellPosition, Bestellung, Lieferantenrechnung
from apps.finanzen.models import Bankumsatz, Zahlung
from apps.kern import heute
from apps.kern.models import Mandant
from apps.lager.models import Lagerbewegung
from apps.shop.models import Shop, ShopBestellung
from apps.stammdaten.models import Artikel, ArtikelMandant, Kunde, Lieferant, Steuersatz
from apps.verkauf import versandliste
from apps.verkauf.models import Beleg, Belegart, Position, Versand, Wiedervorlage


class Basis(TestCase):
    def setUp(self):
        self.heute = timezone.localdate()
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.fremd = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.kunde = Kunde.objects.create(nummer="1", name1="Kunde GmbH")
        self.lf = Lieferant.objects.create(nummer="L1", name1="Lieferant AG")
        self.st = Steuersatz.objects.create(bezeichnung="19", prozent=D("19"))
        self.maus = self.artikel("A1")
        self.user = get_user_model().objects.create_user("t", password="x" * 14, is_staff=True)
        self.client.force_login(self.user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def artikel(self, nummer, **extra):
        return Artikel.objects.create(nummer=nummer, bezeichnung=f"Artikel {nummer}", steuersatz=self.st, **extra)

    def lager(self, menge, artikel=None, mandant=None):
        Lagerbewegung.objects.create(mandant=mandant or self.m, artikel=artikel or self.maus, art="AB", menge=D(menge))

    def bestellung(self, menge="1", artikel=None, mandant=None, nummer="AB1", **position):
        b = Beleg.objects.create(mandant=mandant or self.m, art=Belegart.AUFTRAG, kunde=self.kunde, nummer=nummer)
        Position.objects.create(beleg=b, artikel=artikel or self.maus, bezeichnung="x", menge=D(menge), einzelpreis=D("10"), **position)
        return b

    def beleg(self, art, abgeschlossen=True, brutto="119", mandant=None, **extra):
        b = Beleg.objects.create(mandant=mandant or self.m, art=art, kunde=self.kunde, **extra)
        Beleg.objects.filter(pk=b.pk).update(abgeschlossen=abgeschlossen, summe_brutto=D(brutto), abgeschlossen_am=timezone.now())
        b.refresh_from_db()
        return b

    def gruppe(self, schluessel, mandant=None):
        liste = heute.gruppen(mandant or self.m, self.heute, nur=schluessel)
        return liste[0] if liste else {"anzahl": 0, "zeilen": []}


@override_settings(SECURE_SSL_REDIRECT=False)
class LieferbarTest(Basis):
    def test_lieferbar_nur_mit_genug_freiem_bestand_und_nur_eigener_mandant(self):
        self.lager("2")
        passt = self.bestellung("2")
        self.bestellung("5", mandant=self.fremd, nummer="AB9")
        self.assertEqual(heute.lieferbare_bestellungen(self.m), [passt])
        self.assertEqual(heute.lieferbare_bestellungen(self.fremd), [])

    def test_fremde_reservierung_zaehlt_als_nicht_vorhanden(self):
        self.lager("3")
        a = self.bestellung("2")
        b = self.bestellung("2", nummer="AB2")
        self.assertEqual(heute.lieferbare_bestellungen(self.m), [])  # beide reservieren, für keine bleibt genug
        Position.objects.filter(beleg=b).update(reservieren=False)  # ohne Haken „R“ hält b nichts fest
        self.assertEqual(heute.lieferbare_bestellungen(self.m), [a])

    def test_teilweise_lieferbar_und_preislistenposition_zaehlen_nicht(self):
        self.lager("10")
        knapp = self.bestellung("1")
        Position.objects.create(beleg=knapp, artikel=self.artikel("A2"), bezeichnung="fehlt", menge=D("1"), einzelpreis=D("1"))
        from apps.stammdaten.models import Preislistenartikel
        p = self.bestellung("1", nummer="AB2")
        eintrag = Preislistenartikel.objects.create(lieferant=self.lf, bestellnummer="X1", bezeichnung="P-Teil", ek=D("1"))
        Position.objects.create(beleg=p, preisliste_artikel=eintrag, bezeichnung="P-Teil", menge=D("1"), einzelpreis=D("1"))
        self.assertEqual(heute.lieferbare_bestellungen(self.m), [])

    def test_gruppenkomponenten_werden_geprueft(self):
        kopf_artikel = self.artikel("G1", typ="G")
        b = self.bestellung("1", artikel=kopf_artikel, typ="G")
        kopf = b.positionen.get()
        Position.objects.create(beleg=b, gruppe=kopf, artikel=self.maus, bezeichnung="Teil", menge=D("2"), einzelpreis=D("0"))
        self.lager("1")
        self.assertEqual(heute.lieferbare_bestellungen(self.m), [])
        self.lager("1")
        self.assertEqual(heute.lieferbare_bestellungen(self.m), [b])

    def test_wareneingang_zeigt_nur_neu_lieferbare_und_reserviert_nichts(self):
        self.lager("1")
        schon = self.bestellung("1", nummer="AB1")
        neu_art = self.artikel("A2")
        neu = self.bestellung("2", artikel=neu_art, nummer="AB2")
        zu_gross = self.bestellung("9", artikel=self.artikel("A3"), nummer="AB3")
        we = einkauf.wareneingang_anlegen(self.m, self.lf)
        einkauf.wareneingang_erfassen(we, neu_art, D("2"), D("1"))
        einkauf.wareneingang_erfassen(we, self.maus, D("1"), D("1"))
        einkauf.wareneingang_erfassen(we, zu_gross.positionen.get().artikel, D("1"), D("1"))
        self.assertEqual(heute.durch_wareneingang_lieferbar(we), [])  # ungebucht: noch keine Ware da
        anzahl = Position.objects.count()
        antwort = self.client.post(reverse("einkauf:wareneingang_buchen", args=[we.pk]), {"versandkosten": "0"}, follow=True)
        self.assertEqual(antwort.context["lieferbar"], [neu])
        self.assertContains(antwort, "Ware ist da")
        self.assertNotIn(schon, antwort.context["lieferbar"])
        self.assertEqual(Position.objects.count(), anzahl)
        self.assertFalse(Beleg.objects.filter(art=Belegart.LIEFERSCHEIN).exists())
        ohne = self.client.get(reverse("einkauf:wareneingang", args=[we.pk]))  # späterer Aufruf: kein Hinweis
        self.assertNotContains(ohne, "Ware ist da")


@override_settings(SECURE_SSL_REDIRECT=False)
class GruppenTest(Basis):
    def test_zu_versenden(self):
        def schein(abgeschlossen=True, **extra):
            b = self.beleg(Belegart.LIEFERSCHEIN, abgeschlossen=False, **extra)
            Position.objects.create(beleg=b, artikel=self.maus, bezeichnung="x", menge=D("1"), einzelpreis=D("10"))
            Beleg.objects.filter(pk=b.pk).update(abgeschlossen=abgeschlossen)
            return b
        offen = schein(versandart="per DHL Frei")
        schein(versandart="Abholung")
        schein(abgeschlossen=False, versandart="per Post")
        versendet = schein(versandart="per DHL Frei")
        Versand.objects.create(beleg=versendet)
        berechnet = schein(versandart="per Post")
        Versand.objects.create(beleg=self.beleg(Belegart.RECHNUNG, vorgaenger=berechnet))
        alt = schein(versandart="per DHL Frei")  # älter als die Versandliste zurückschaut
        Beleg.objects.filter(pk=alt.pk).update(abgeschlossen_am=timezone.now() - timedelta(days=versandliste.TAGE + 1))
        g = self.gruppe("versand")
        self.assertEqual((g["anzahl"], g["zeilen"][0]["url"]), (1, reverse("verkauf:beleg", args=[offen.pk])))
        self.assertEqual(g["anzahl"], len(versandliste.zu_versenden(self.m)))  # eine Quelle, gleiche Zahl
        self.assertEqual(g["url"], reverse("verkauf:versandliste"))

    def test_skonto(self):
        def re(nr, tage, **extra):
            return Lieferantenrechnung.objects.create(
                mandant=self.m, lieferant=self.lf, rechnungsnummer=nr, datum=self.heute, faellig=self.heute + timedelta(days=30),
                netto=D("100"), brutto=D("119"), skonto_prozent=D("2"), skonto_bis=self.heute + timedelta(days=tage), **extra)
        re("bald", 3)
        re("spaet", 4)
        re("vorbei", -1)
        re("exportiert", 1, status="exportiert")
        re("bezahlt", 1, status="bezahlt")
        re("gesperrt", 1, zahlsperre=True)
        g = self.gruppe("skonto")
        self.assertEqual([(z["titel"], z["betrag"]) for z in g["zeilen"]], [("bald", D("116.62"))])

    def test_proforma_erst_nach_voller_zahlung(self):
        pf = self.beleg(Belegart.PROFORMA, nummer="PF1")
        Zahlung.objects.create(mandant=self.m, beleg=pf, betrag=D("100"), datum=self.heute)
        self.assertEqual(self.gruppe("proforma")["anzahl"], 0)
        Zahlung.objects.create(mandant=self.m, beleg=pf, betrag=D("19"), datum=self.heute)
        self.assertEqual(self.gruppe("proforma")["anzahl"], 1)
        self.beleg(Belegart.RECHNUNG, vorgaenger=pf)
        self.assertEqual(self.gruppe("proforma")["anzahl"], 0)

    def test_bank_nur_offene_eingaenge(self):
        for i, (betrag, status, mandant) in enumerate([("5", "offen", self.m), ("-5", "offen", self.m), ("5", "zugeordnet", self.m),
                                                        ("5", "offen", self.fremd)]):
            Bankumsatz.objects.create(mandant=mandant, buchungsdatum=self.heute, betrag=D(betrag), status=status, pruefsumme=str(i))
        self.assertEqual(self.gruppe("bank")["anzahl"], 1)

    def test_ueberfaellige_lieferungen(self):
        def best(nr, tage, status="bestellt", geliefert="0"):
            b = Bestellung.objects.create(mandant=self.m, lieferant=self.lf, nummer=nr, status=status,
                                          liefertermin=self.heute + timedelta(days=tage))
            BestellPosition.objects.create(bestellung=b, artikel=self.maus, bezeichnung="x", menge=D("2"), ek=D("1"), geliefert=D(geliefert))
        best("BE1", -1)
        best("BE2", 0)
        best("BE3", -1, status="entwurf")
        best("BE4", -1, status="teil", geliefert="2")
        self.assertEqual([z["titel"] for z in self.gruppe("lieferungen")["zeilen"]], ["BE1"])

    def test_mindestbestand_wie_bestellvorschlag(self):
        zwei, drei = self.artikel("A2"), self.artikel("A3")
        for a in (self.maus, zwei, drei):
            ArtikelMandant.objects.create(artikel=a, mandant=self.m, mindestbestand=2)
        self.lager("2")
        self.lager("2", zwei)
        self.lager("1", drei)
        self.bestellung("1", artikel=zwei)  # Kundenbedarf drückt unter den Mindestbestand
        erwartet = sorted(z["artikel"].pk for z in einkauf.bestellvorschlag(self.m) if "Mindestbestand" in z["grund"])
        self.assertEqual(sorted(a.pk for a in heute.unter_mindestbestand(self.m)), erwartet)
        self.assertEqual(erwartet, sorted([zwei.pk, drei.pk]))
        self.assertEqual(heute.unter_mindestbestand(self.fremd), [])

    def test_wiedervorlagen_und_shop_nur_unbearbeitete(self):
        Wiedervorlage.objects.create(mandant=self.m, kunde=self.kunde, faellig=self.heute, text="heute")
        Wiedervorlage.objects.create(mandant=self.m, kunde=self.kunde, faellig=self.heute + timedelta(days=1), text="morgen")
        Wiedervorlage.objects.create(mandant=self.fremd, kunde=self.kunde, faellig=self.heute, text="fremd")
        shop = Shop.objects.create(mandant=self.m, name="S", url="https://s.example", client_id="x")
        offen = self.bestellung(nummer="AB1")
        erledigt = self.bestellung(nummer="AB2")
        Beleg.objects.filter(pk=erledigt.pk).update(art=Belegart.RECHNUNG)  # umgewandelt: bearbeitet
        ShopBestellung.objects.create(shop=shop, shop_id_extern="1", bestellnummer="S1", beleg=offen)
        ShopBestellung.objects.create(shop=shop, shop_id_extern="2", bestellnummer="S2", beleg=erledigt)
        self.assertEqual(self.gruppe("wiedervorlagen")["anzahl"], 1)
        self.assertEqual([z["titel"] for z in self.gruppe("shop")["zeilen"]], ["AB1"])


@override_settings(SECURE_SSL_REDIRECT=False)
class SeiteTest(Basis):
    def test_leer_zeigt_alles_erledigt(self):
        antwort = self.client.get(reverse("heute"))
        self.assertContains(antwort, "Alles erledigt")
        self.assertEqual(heute.uebersicht(self.m), {"gruppen": [], "gesamt": 0})
        self.assertContains(self.client.get(reverse("dashboard")), "Heute dran: 0 offen")

    def test_acht_zeilen_dann_alle_anzeigen(self):
        for i in range(10):
            Wiedervorlage.objects.create(mandant=self.m, kunde=self.kunde, faellig=self.heute, text=f"Notiz {i}")
        antwort = self.client.get(reverse("heute"))
        g = antwort.context["gruppen"][0]
        self.assertEqual((g["anzahl"], len(g["zeilen"])), (10, 8))
        self.assertContains(antwort, "alle 10 anzeigen")
        alle = self.client.get(reverse("heute"), {"gruppe": "wiedervorlagen"})
        self.assertEqual(len(alle.context["gruppen"][0]["zeilen"]), 10)
        self.assertEqual(self.client.get(reverse("heute"), {"gruppe": "quatsch"}).status_code, 200)
        self.assertContains(self.client.get(reverse("dashboard")), "Heute dran: 10 offen")

    def test_menue_und_anmeldung(self):
        self.assertContains(self.client.get(reverse("heute")), f'href="{reverse("heute")}" title="Heute dran"')
        self.client.logout()
        self.assertIn("login", self.client.get(reverse("heute"))["Location"])
