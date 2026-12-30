"""Online-Artikel ohne Lieferantenquelle abschalten (Entscheidung des Nutzers 06.12.2026)."""
import io
from datetime import timedelta
from decimal import Decimal as D
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from apps.kern.models import AenderungsProtokoll, Mandant
from apps.lager.models import Bewegungsart, Lagerbewegung
from apps.stammdaten.models import Artikel, Lieferant, Preislistenartikel, Steuersatz

from . import ohne_quelle
from .models import Preislistenimport
from .test_preislisten import profil


class OhneQuelleTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.lf = Lieferant.objects.create(nummer="L1", name1="Kosatec", kurzname="Kosatec")
        self.profil = profil(self.lf)
        self.st = Steuersatz.objects.get(nummer=1)
        self.verknuepft = self.a("1", "H510M H V2")
        self.gleiche_hnr = self.a("2", "B550 AORUS ELITE V2")
        self.weg = self.a("3", "ALT-1")
        self.ohne_hnr = self.a("4", "")
        self.windows = self.a("5", "", ohne_lieferantenupdate=True)
        self.lager = self.a("6", "ALT-2")
        self.offline = self.a("7", "ALT-3", online=False)
        Preislistenartikel.objects.create(lieferant=self.lf, bestellnummer="K1", herstellernummer="ANDERS", bezeichnung="x",
                                          ek=D("1"), bestand=0, artikel=self.verknuepft)  # Bestand 0 genügt
        Preislistenartikel.objects.create(lieferant=self.lf, bestellnummer="K2", herstellernummer="b550 aorus elite v2 ",
                                          bezeichnung="x", ek=D("1"), bestand=0)
        Lagerbewegung.objects.create(mandant=self.m, artikel=self.lager, art=Bewegungsart.ANFANGSBESTAND, menge=D("1"))

    def a(self, nr, hnr, **kw):
        return Artikel.objects.create(nummer=nr, typ=kw.pop("typ", "A"), bezeichnung=f"Artikel {nr}", herstellernummer=hnr,
                                      steuersatz=self.st, online=kw.pop("online", True), **kw)

    def importlauf(self, **kw):
        return Preislistenimport.objects.create(profil=self.profil, **kw)

    def test_kandidaten(self):
        self.assertEqual([a.nummer for a in ohne_quelle.kandidaten()], ["3", "4"])

    def test_befehl_vorschau_und_ausfuehren(self):
        self.importlauf()
        aus = io.StringIO()
        call_command("artikel_ohne_lieferant", stdout=aus)
        self.assertIn("2 Artikel und", aus.getvalue())
        self.weg.refresh_from_db()
        self.assertTrue(self.weg.online)
        call_command("artikel_ohne_lieferant", "--ausfuehren", stdout=io.StringIO())
        self.weg.refresh_from_db()
        self.assertEqual((self.weg.online, self.weg.nicht_aktiv), (False, True))
        self.assertTrue(AenderungsProtokoll.objects.filter(tabelle="stammdaten.Artikel", datensatz_id=str(self.weg.pk)).exists())
        for a in (self.verknuepft, self.gleiche_hnr, self.windows, self.lager):
            a.refresh_from_db()
            self.assertEqual((a.online, a.nicht_aktiv), (True, False), a.nummer)

    def test_befehl_warnt_bei_alter_preisliste(self):
        aus = io.StringIO()
        call_command("artikel_ohne_lieferant", stdout=aus)
        self.assertIn("ACHTUNG", aus.getvalue())

    def test_automatisch(self):
        self.importlauf()
        meldung = ohne_quelle.automatisch()
        self.assertIn("abgeschaltet: 3, 4", meldung)
        self.assertFalse(Artikel.objects.get(nummer="3").online)

    def test_automatisch_nicht_bei_alter_oder_unvollstaendiger_preisliste(self):
        lauf = self.importlauf()
        Preislistenimport.objects.filter(pk=lauf.pk).update(zeitpunkt=timezone.now() - timedelta(days=4))
        self.assertIn("älter als 3 Tage", ohne_quelle.automatisch())
        self.importlauf(status="zur_pruefung")
        self.assertIn("nicht vollständig", ohne_quelle.automatisch())
        self.importlauf(meldung="1 neu – ACHTUNG: 900 von bisher 1000 Artikeln stehen nicht mehr in der Liste")
        self.assertIn("nicht vollständig", ohne_quelle.automatisch())
        self.assertTrue(Artikel.objects.get(nummer="3").online)

    def test_automatisch_hoechstens(self):
        self.importlauf()
        with mock.patch.object(ohne_quelle, "AUTO_HOECHSTENS", 1):
            self.assertIn("nichts abgeschaltet", ohne_quelle.automatisch())
        self.assertTrue(Artikel.objects.get(nummer="3").online)

    def test_nach_preislistenabruf(self):
        self.profil.quelle = "url"
        self.profil.save()
        with mock.patch("apps.einkauf.preislisten.abrufen", return_value=("liste.csv", b"")), \
                mock.patch("apps.einkauf.preislisten.importieren", side_effect=lambda p, i, d: self.importlauf(meldung="ok")):
            aus = io.StringIO()
            call_command("preislisten_abrufen", "--alle", stdout=aus, stderr=io.StringIO())
        self.assertIn("Artikel ohne Lieferant abgeschaltet: 3, 4", aus.getvalue())

    def test_haken_heisst_ohne_lieferantenupdate(self):
        feld = Artikel._meta.get_field("ohne_lieferantenupdate")
        self.assertEqual(feld.verbose_name, "ohne Lieferantenupdate")
        self.assertIn("nie automatisch offline", feld.help_text)

    def test_haken_im_reiter_online_unter_online(self):
        from apps.stammdaten.forms import ARTIKEL_TABS
        online = next(f for k, _, f in ARTIKEL_TABS if k == "online")
        self.assertEqual(online[:2], ["online", "ohne_lieferantenupdate"])


class GruppenTest(OhneQuelleTest):
    """Gruppenartikel mit Komponente ohne Lieferant oder nicht aktiv gehen offline (Entscheidung des Nutzers 06.12.2026)."""

    def setUp(self):
        super().setUp()
        from apps.stammdaten.models import GruppenKomponente
        self.teil_weg = self.a("K1", "WEG-1", online=False)  # Komponente selbst nicht online, kein Lieferant
        self.teil_inaktiv = self.a("K2", "", online=False, nicht_aktiv=True, ohne_lieferantenupdate=True)
        self.pc_weg = self.a("G1", "", typ="G")
        self.pc_inaktiv = self.a("G2", "", typ="G")
        self.pc_gut = self.a("G3", "", typ="G")
        GruppenKomponente.objects.create(gruppe=self.pc_weg, komponente=self.teil_weg)
        GruppenKomponente.objects.create(gruppe=self.pc_weg, komponente=self.verknuepft)
        GruppenKomponente.objects.create(gruppe=self.pc_inaktiv, komponente=self.teil_inaktiv)
        GruppenKomponente.objects.create(gruppe=self.pc_gut, komponente=self.verknuepft)
        GruppenKomponente.objects.create(gruppe=self.pc_gut, komponente=self.windows)

    def test_kandidaten(self):
        self.assertEqual([(g.nummer, [k.nummer for k in ks]) for g, ks in ohne_quelle.gruppen_kandidaten()],
                         [("G1", ["K1"]), ("G2", ["K2"])])

    def test_automatisch_gruppe_nur_offline(self):
        self.importlauf()
        meldung = ohne_quelle.automatisch()
        self.assertIn("Gruppenartikel offline: G1 (wegen K1); G2 (wegen K2)", meldung)
        g1 = Artikel.objects.get(nummer="G1")
        self.assertEqual((g1.online, g1.nicht_aktiv), (False, False))
        self.assertIsNotNone(g1.ohne_lieferant_offline_am)
        self.assertTrue(Artikel.objects.get(nummer="G3").online)

    def test_liste(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse
        self.importlauf()
        ohne_quelle.automatisch()
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        r = self.client.get(reverse("stammdaten:ohne_lieferant"))
        # 3 und 4 sind „nicht aktiv“ und stecken in keinem Gruppenartikel: erledigt, nicht mehr gemeldet (Entscheidung 08.12.2026)
        self.assertContains(r, "Von WaWOK offline genommen (2)")
        self.assertContains(r, "Komponente tauschen:")
        self.assertContains(r, "(nicht aktiv)")
        self.assertContains(self.client.get(reverse("lager:uebersicht")), "Ohne Lieferant (2)")
        self.assertContains(r, '<span class="hinweis-zahl">2</span>')  # Info-Symbol in der Kopfzeile
        self.assertContains(r, "Komponente tauschen: K1 Artikel K1 (kein Lieferant)")  # Grund beim Aufklappen
        self.assertContains(r, "Komponente tauschen: K2 Artikel K2 (nicht aktiv)")
        self.assertNotContains(r, "Kein Lieferant führt den Artikel (Herstellernummer in keiner Preisliste).")
        self.assertNotContains(r, "Artikel 3</a>")

    def test_nicht_aktiv_in_gruppe_bleibt_gemeldet(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from apps.stammdaten.models import GruppenKomponente
        self.importlauf()
        ohne_quelle.automatisch()
        GruppenKomponente.objects.create(gruppe=self.pc_gut, komponente=self.weg)  # 3 steckt in einem aktiven Gruppenartikel
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        r = self.client.get(reverse("stammdaten:ohne_lieferant"))
        self.assertContains(r, "Von WaWOK offline genommen (3)")
        self.assertContains(r, "Kein Lieferant führt den Artikel (Herstellernummer in keiner Preisliste).")
        self.pc_gut.nicht_aktiv = True  # Gruppe selbst erledigt: dann auch die Komponente
        self.pc_gut.save()
        self.assertEqual(ohne_quelle.meldenswert(Artikel.objects.filter(nummer__in=["3", "4"])).count(), 0)
