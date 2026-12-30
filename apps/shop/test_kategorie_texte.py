"""Kategorien: Kurzbeschreibung, Metatitel, Keywords und Meta-Description gehen an die zugeordnete Shop-Kategorie (Wunsch des Nutzers 18.12.2026)."""
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Kategorie, Steuersatz

from . import services
from .models import Shop, ShopKategorie
from .shopware import ShopFehler
from .tests import FakeClient


@override_settings(SECURE_SSL_REDIRECT=False)
class KategorieTexteTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        Steuersatz.objects.create(bezeichnung="19t", prozent=Decimal("19"))
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        self.k = Kategorie.objects.create(name="Bildschirme", nummer="101", online=True, kurzbeschreibung="Monitore aller Größen.\n\nAb 22 Zoll.",
                                          meta_titel="Bildschirme kaufen", keywords="Monitor, TFT", meta_description="Große Auswahl an Monitoren")
        self.z = ShopKategorie.objects.create(shop=self.shop, kategorie=self.k, kategorie_id_extern="k-bild")

    def sw(self):
        c = FakeClient(self.shop)
        c.shop_kategorien = [{"id": "k-bild", "name": "Bildschirme", "parentId": None, "active": True}]
        return c

    def test_texte_gehen_einmal_raus(self):
        c = self.sw()
        self.assertEqual(services.kategorie_texte_senden(self.shop, c), 1)
        self.assertEqual(c.kategorien_geschrieben, [{
            "id": "k-bild", "description": "<p>Monitore aller Größen.</p>\n\n<p>Ab 22 Zoll.</p>", "metaTitle": "Bildschirme kaufen",
            "keywords": "Monitor, TFT", "metaDescription": "Große Auswahl an Monitoren"}])
        d = self.sw()
        self.assertEqual(services.kategorie_texte_senden(self.shop, d), 0)  # unverändert: nichts
        self.assertFalse(hasattr(d, "kategorien_geschrieben"))

    def test_geleertes_feld_wird_im_shop_geleert_leeres_bleibt_unberuehrt(self):
        services.kategorie_texte_senden(self.shop, self.sw())
        Kategorie.objects.filter(pk=self.k.pk).update(meta_titel="")
        c = self.sw()
        services.kategorie_texte_senden(self.shop, c)
        self.assertIsNone(c.kategorien_geschrieben[0]["metaTitle"])
        leer = Kategorie.objects.create(name="Leer", online=True)
        ShopKategorie.objects.create(shop=self.shop, kategorie=leer, kategorie_id_extern="k-leer")
        d = self.sw()
        self.assertEqual(services.kategorie_texte_senden(self.shop, d), 0)  # nie Texte in WaWOK: Shop bleibt, wie er ist

    def test_offline_und_im_shop_geloescht_werden_nicht_gesendet(self):
        Kategorie.objects.filter(pk=self.k.pk).update(online=False)
        self.assertEqual(services.kategorie_texte_senden(self.shop, self.sw()), 0)
        Kategorie.objects.filter(pk=self.k.pk).update(online=True)
        c = self.sw()
        c.shop_kategorien = [{"id": "andere", "name": "X", "parentId": None, "active": True}]
        self.assertEqual(services.kategorie_texte_senden(self.shop, c), 0)
        self.assertFalse(ShopKategorie.objects.filter(pk=self.z.pk).exists())  # Zuordnung zur gelöschten Shop-Kategorie entfernt

    def test_fehler_wird_beim_naechsten_abgleich_nachgeholt(self):
        c = self.sw()
        c.kategorie_fehler = ShopFehler("Shop antwortet mit 500")
        services.abgleichen(self.shop, c)
        self.z.refresh_from_db()
        self.assertEqual(self.z.gesendete_texte, {})
        d = self.sw()
        services.abgleichen(self.shop, d)
        self.assertEqual(d.kategorien_geschrieben[0]["metaTitle"], "Bildschirme kaufen")

    def test_felder_in_der_verwaltung(self):
        self.client.force_login(get_user_model().objects.create_superuser("t", "t@example.test", "x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        r = self.client.get(reverse("admin:stammdaten_kategorie_change", args=[self.k.pk]))
        for name in ("kurzbeschreibung", "meta_titel", "keywords", "meta_description"):
            self.assertContains(r, f'name="{name}"')
