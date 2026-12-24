"""Gespeicherte Filter in „Alle Belege“: je Benutzer und Mandant speichern, aufrufen, umbenennen, löschen."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern import filterspeicher
from apps.kern.models import GespeicherterFilter, Mandant


@override_settings(SECURE_SSL_REDIRECT=False)
class FilterspeicherTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.m2 = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel")
        self.anna = get_user_model().objects.create_user("anna", password="x" * 14)
        self.ben = get_user_model().objects.create_user("ben", password="x" * 14)
        self.client.force_login(self.anna)
        self.waehle(self.m)

    def waehle(self, mandant):
        s = self.client.session
        s["mandant_id"] = mandant.pk
        s.save()

    def speichern(self, name, parameter, liste="belege"):
        return self.client.post(reverse("filter_speichern", args=[liste]), {"name": name, "parameter": parameter})

    def test_speichern_und_schnellwahl(self):
        antwort = self.speichern("Meine  offenen Angebote", "art=AN&status=offen&seite=3&pos=7")
        eintrag = GespeicherterFilter.objects.get()
        self.assertEqual((eintrag.name, eintrag.parameter, eintrag.benutzer, eintrag.mandant),
                         ("Meine offenen Angebote", "art=AN&status=offen", self.anna, self.m))
        self.assertRedirects(antwort, reverse("verkauf:belege") + "?art=AN&status=offen", fetch_redirect_response=False)
        seite = self.client.get(reverse("verkauf:belege"), {"art": "AN", "status": "offen"})
        self.assertContains(seite, "Meine offenen Angebote")
        self.assertContains(seite, 'href="?art=AN&amp;status=offen" aria-current="true"')
        self.assertNotContains(self.client.get(reverse("verkauf:belege"), {"art": "RE"}), 'aria-current="true">Meine')

    def test_gleicher_name_ueberschreibt(self):
        self.speichern("A", "art=AN")
        self.speichern("A", "art=RE")
        self.assertEqual(list(GespeicherterFilter.objects.values_list("parameter", flat=True)), ["art=RE"])

    def test_ohne_name_oder_filter_wird_nichts_gespeichert(self):
        for name, parameter in (("", "art=AN"), ("x" * 61, "art=AN"), ("leer", ""), ("nur seite", "seite=2"), ("lang", "q=" + "a" * 1100)):
            self.speichern(name, parameter)
        self.assertFalse(GespeicherterFilter.objects.exists())

    def test_je_benutzer_und_mandant_getrennt(self):
        self.speichern("Annas", "art=AN")
        sichtbar = lambda: [f.name for f in self.client.get(reverse("verkauf:belege")).context["filter_eintraege"]]
        self.assertEqual(sichtbar(), ["Annas"])
        self.waehle(self.m2)
        self.assertEqual(sichtbar(), [])
        self.client.force_login(self.ben)
        self.waehle(self.m)
        self.assertEqual(sichtbar(), [])
        pk = GespeicherterFilter.objects.get().pk
        antwort = self.client.post(reverse("filter_aendern", args=["belege", pk]), {"aktion": "loeschen"})
        self.assertEqual(antwort.status_code, 404)
        self.assertTrue(GespeicherterFilter.objects.exists())

    def test_umbenennen_und_loeschen(self):
        self.speichern("A", "art=AN")
        self.speichern("B", "art=RE")
        a = GespeicherterFilter.objects.get(name="A")
        url = reverse("filter_aendern", args=["belege", a.pk])
        self.client.post(url, {"aktion": "umbenennen", "name": "B"})  # vergeben
        self.client.post(url, {"aktion": "umbenennen", "name": ""})
        a.refresh_from_db()
        self.assertEqual(a.name, "A")
        self.client.post(url, {"aktion": "umbenennen", "name": "C"})
        a.refresh_from_db()
        self.assertEqual(a.name, "C")
        self.client.post(url, {"aktion": "loeschen"})
        self.assertEqual(list(GespeicherterFilter.objects.values_list("name", flat=True)), ["B"])

    def test_grenze_unbekannte_liste_und_get(self):
        for i in range(filterspeicher.FILTER_JE_LISTE_MAX + 1):
            self.speichern(f"F{i}", "art=AN")
        self.assertEqual(GespeicherterFilter.objects.count(), filterspeicher.FILTER_JE_LISTE_MAX)
        self.assertEqual(self.speichern("x", "art=AN", liste="quatsch").status_code, 404)
        self.assertEqual(self.client.get(reverse("filter_speichern", args=["belege"])).status_code, 405)

    def test_ohne_anmeldung(self):
        self.client.logout()
        self.assertIn("login", self.speichern("x", "art=AN")["Location"])
