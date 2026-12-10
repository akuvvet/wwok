"""Wunsch des Nutzers 07.12.2026: Kategorien überall mit Nummer in Klammern und als Suchfeld; beim Anlegen schlägt die
Verwaltung die Nummer nach dem Schema vor (Oberkategorie 103 → 103101, 103102 …)."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant

from .models import Kategorie, Leistungskategorie


class NummerVorschlagTest(TestCase):
    def setUp(self):
        self.pc = Kategorie.objects.create(nummer="103", name="PC-Systeme")
        Kategorie.objects.create(nummer="101", name="Bildschirme")
        self.amd = Kategorie.objects.create(nummer="103101", name="AMD-PC", eltern=self.pc)
        Kategorie.objects.create(nummer="103102", name="Intel-PC", eltern=self.pc)
        Kategorie.objects.create(nummer="1031011", name="DualCore", eltern=self.amd)
        Kategorie.objects.create(nummer="1031012", name="QuadCore", eltern=self.amd)
        self.leer = Kategorie.objects.create(nummer="102", name="Gehäuse")  # ohne Unterkategorien
        self.ohne = Kategorie.objects.create(name="Sonstiges")  # ohne Nummer

    def test_schema(self):
        v = Kategorie.nummer_vorschlaege()
        self.assertEqual(v[""], "104")  # oberste Ebene: nach der höchsten
        self.assertEqual(v[str(self.pc.pk)], "103103")  # wie 103101, 103102
        self.assertEqual(v[str(self.amd.pk)], "1031013")  # dritte Ebene einstellig
        self.assertEqual(v[str(self.leer.pk)], "102101")  # zweite Ebene ohne Geschwister: ab 101
        intel = Kategorie.objects.get(nummer="103102")
        self.assertEqual(v[str(intel.pk)], "1031021")  # tiefer ohne Geschwister: ab 1
        self.assertEqual(v[str(self.ohne.pk)], "")  # Oberkategorie ohne Nummer: kein Vorschlag

    def test_vergebene_nummer_wird_uebersprungen(self):
        Kategorie.objects.create(nummer="103103", name="anderswo", eltern=self.leer)  # liegt woanders, ist aber vergeben
        self.assertEqual(Kategorie.nummer_vorschlaege()[str(self.pc.pk)], "103104")

    def test_mit_nummer(self):
        self.assertEqual(Kategorie.objects.get(nummer="1031011").mit_nummer(), "PC-Systeme › AMD-PC › DualCore (1031011)")
        self.assertEqual(self.ohne.mit_nummer(), "Sonstiges")


@override_settings(SECURE_SSL_REDIRECT=False)
class KategorieAuswahlTest(TestCase):
    def setUp(self):
        self.pc = Kategorie.objects.create(nummer="103", name="PC-Systeme")
        self.amd = Kategorie.objects.create(nummer="103101", name="AMD-PC", eltern=self.pc)
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()

    def test_verwaltung_anlegen(self):
        html = self.client.get(reverse("admin:stammdaten_kategorie_add")).content.decode()
        self.assertIn('data-suchauswahl="kategorie"', html)
        self.assertIn(">PC-Systeme › AMD-PC (103101)</option>", html)
        self.assertIn('id="nummer-vorschlaege"', html)
        self.assertIn(f'"{self.pc.pk}": "103102"', html)
        self.assertIn("Schema: Nummer der Oberkategorie", html)

    def test_verwaltung_aendern_ohne_sich_selbst_und_unterkategorien(self):
        html = self.client.get(reverse("admin:stammdaten_kategorie_change", args=[self.pc.pk])).content.decode()
        self.assertNotIn(">PC-Systeme (103)</option>", html)
        self.assertNotIn("AMD-PC (103101)</option>", html)
        r = self.client.post(reverse("admin:stammdaten_kategorie_add"), {"name": "Ryzen", "nummer": "1031011", "eltern": self.amd.pk})
        self.assertEqual(r.status_code, 302)
        self.assertEqual(Kategorie.objects.get(nummer="1031011").eltern, self.amd)

    def test_artikelmaske_und_filter(self):
        Leistungskategorie.objects.create(nummer="L7", name="Montage")
        html = self.client.get(reverse("stammdaten:artikel_neu")).content.decode()
        self.assertIn(">PC-Systeme › AMD-PC (103101)</option>", html)  # Kategorie und weitere Kategorien
        self.assertIn(">Montage (L7)</option>", html)
        self.assertIn('data-suchauswahl="leistungskategorie"', html)
        for url in ("lager:uebersicht", "lager:inventur_liste"):
            with self.subTest(url):
                html = self.client.get(reverse(url)).content.decode()
                self.assertIn('name="kategorie" data-suchauswahl="kategorie"', html)
                self.assertIn(">PC-Systeme › AMD-PC (103101)</option>", html)


@override_settings(SECURE_SSL_REDIRECT=False)
class KategorieListeSortierungTest(TestCase):
    """Wunsch des Nutzers 10.12.2026: Verwaltung → Kategorien erst nach Nummer, dann nach Name; ohne Nummer am Ende."""

    def test_nummer_dann_name(self):
        Kategorie.objects.create(name="Zubehör")  # ohne Nummer
        Kategorie.objects.create(name="Aaa ohne Nummer")
        b = Kategorie.objects.create(nummer="101", name="Bildschirme")
        Kategorie.objects.create(nummer="102", name="Gehäuse")
        Kategorie.objects.create(nummer="101102", name="TFT 43cm", eltern=b)
        Kategorie.objects.create(nummer="101101", name="Display-Zubehör", eltern=b)
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        r = self.client.get(reverse("admin:stammdaten_kategorie_changelist"))
        namen = [k.name for k in r.context["cl"].result_list]
        self.assertEqual(namen, ["Bildschirme", "Display-Zubehör", "TFT 43cm", "Gehäuse", "Aaa ohne Nummer", "Zubehör"])
