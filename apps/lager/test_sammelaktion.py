"""Sammeländerung in Artikel & Bestand: online, Lagerplatz und VK in Prozent (Auftrag 24.12.2026)."""
from decimal import Decimal as D

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import AenderungsProtokoll, Mandant
from apps.stammdaten.models import Artikel, ArtikelMandant, Steuersatz


@override_settings(SECURE_SSL_REDIRECT=False)
class SammelaktionTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.m2 = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        st = Steuersatz.objects.create(bezeichnung="19", prozent=D("19"))
        self.a = Artikel.objects.create(nummer="A1", bezeichnung="Netzteil", steuersatz=st, vk1=D("100"), vk2=D("90"),
                                        ek_manuell=D("85"), vk_min=D("95"))
        self.fix = Artikel.objects.create(nummer="A2", bezeichnung="Windows", steuersatz=st, vk1=D("100"))
        self.auf = Artikel.objects.create(nummer="A3", bezeichnung="Kabel", steuersatz=st, ek_manuell=D("1"))
        ArtikelMandant.objects.create(artikel=self.fix, mandant=self.m2, vk_fix1=True)  # auch der andere Mandant zählt
        self.benutzer = get_user_model().objects.create_user("t", password="x" * 14)
        self.admin = get_user_model().objects.create_user("chef", password="x" * 14, is_staff=True)
        self.anmelden(self.benutzer)

    def anmelden(self, benutzer):
        self.client.force_login(benutzer)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def aktion(self, aktion, **daten):
        daten.setdefault("artikel", [self.a.pk, self.fix.pk, self.auf.pk])
        return self.client.post(reverse("lager:sammelaktion"), {"aktion": aktion, **daten}, follow=True)

    def preise(self):
        for x in (self.a, self.fix, self.auf):
            x.refresh_from_db()
        return self.a.vk1, self.a.vk2, self.fix.vk1, self.auf.vk1

    def aendern(self, prozent, stufe=""):
        r = self.aktion("preis", prozent=prozent, stufe=stufe)
        self.assertTemplateUsed(r, "lager/preis_vorschau.html")
        return r, self.aktion("preis_ausfuehren", prozent=str(r.context["prozent"]), stufe=stufe, stand=r.context["stand"])

    def test_online_und_offline(self):
        self.aktion("online")
        self.assertEqual(Artikel.objects.filter(online=True).count(), 3)
        self.aktion("offline", artikel=[self.a.pk])
        self.assertEqual(Artikel.objects.filter(online=True).count(), 2)

    def test_lagerplatz_nur_im_eigenen_mandanten(self):
        ArtikelMandant.objects.create(artikel=self.a, mandant=self.m2, lagerplatz="Z9")
        self.aktion("lagerplatz", lagerplatz=" R3-1 ")
        plaetze = dict(ArtikelMandant.objects.filter(artikel=self.a).values_list("mandant_id", "lagerplatz"))
        self.assertEqual(plaetze, {self.m.pk: "R3-1", self.m2.pk: "Z9"})
        self.assertEqual(ArtikelMandant.objects.filter(mandant=self.m, lagerplatz="R3-1").count(), 3)
        self.assertContains(self.aktion("lagerplatz", lagerplatz=""), "Bitte einen Lagerplatz")
        self.assertEqual(ArtikelMandant.objects.filter(mandant=self.m, lagerplatz="R3-1").count(), 3)

    def test_preis_vorschau_aendert_nichts_und_warnt(self):
        r = self.aktion("preis", prozent="-6")
        self.assertEqual(self.preise(), (D("100"), D("90"), D("100"), None))
        self.assertEqual([(z["stufe"], z["neu"]) for z in r.context["zeilen"]], [(1, D("94.00")), (2, D("84.60"))])
        self.assertEqual(r.context["zeilen"][0]["warnungen"], ["unter Mindest-VK"])
        self.assertEqual(r.context["zeilen"][1]["warnungen"], ["unter EK", "unter Mindest-VK"])
        self.assertContains(r, "data-frage")

    def test_preis_erhoehen_respektiert_vk_fest_und_aufschlag(self):
        r, _ = self.aendern("10")
        self.assertEqual(self.preise(), (D("110.00"), D("99.00"), D("100"), None))
        self.assertEqual([n for n, _ in r.context["gruende"]], [1, 1])
        self.assertTrue(AenderungsProtokoll.objects.filter(tabelle="stammdaten.Artikel", datensatz_id=str(self.a.pk),
                                                           nachher__vk1="110.00", benutzer=self.benutzer).exists())

    def test_nur_eine_stufe(self):
        self.aendern("10", stufe="2")
        self.assertEqual(self.preise()[:2], (D("100"), D("99.00")))

    def test_senkung_bis_zehn_prozent_ohne_adminrecht(self):
        self.aendern("-10")
        self.assertEqual(self.preise(), (D("90.00"), D("81.00"), D("100"), None))

    def test_senkung_ueber_zehn_prozent_nur_admin(self):
        r = self.aktion("preis", prozent="-10,5")
        self.assertContains(r, "nur ein Admin")
        self.assertTemplateNotUsed(r, "lager/preis_vorschau.html")
        self.anmelden(self.admin)
        stand = self.aktion("preis", prozent="-20").context["stand"]
        self.anmelden(self.benutzer)  # auch mit dem Stand einer Admin-Vorschau nicht
        self.assertContains(self.aktion("preis_ausfuehren", prozent="-20", stand=stand), "nur ein Admin")
        self.assertEqual(self.preise()[0], D("100"))
        self.anmelden(self.admin)
        self.aendern("-20")
        self.assertEqual(self.preise(), (D("80.00"), D("72.00"), D("100"), None))

    def test_nicht_zweimal_und_nicht_auf_altem_stand(self):
        r, _ = self.aendern("10")
        nochmal = self.aktion("preis_ausfuehren", prozent="10", stand=r.context["stand"])
        self.assertContains(nochmal, "seit der Vorschau geändert")
        self.assertEqual(self.preise()[0], D("110.00"))

    def test_ungueltiger_prozentwert(self):
        for wert in ("", "0", "abc", "-100", "2000"):
            r = self.aktion("preis", prozent=wert)
            self.assertTemplateNotUsed(r, "lager/preis_vorschau.html")
        self.assertEqual(self.preise(), (D("100"), D("90"), D("100"), None))

    def test_masken_haben_die_neuen_knoepfe(self):
        r = self.client.get(reverse("lager:uebersicht"))
        for wert in ("online", "offline", "lagerplatz", "preis"):
            self.assertContains(r, f'name="aktion" value="{wert}"')
