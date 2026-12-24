"""Shop-Übersicht (Wunsch des Nutzers 25.12.2026): Kacheln je Aktion, Zusatzseiten als Knöpfe im Kopf,
„Letzter Abgleich“ neben „Zuletzt importierte Bestellungen“, Erklärtexte entfernt."""
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant

from .models import Shop


@override_settings(SECURE_SSL_REDIRECT=False)
class ShopUebersichtTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.shop = Shop.objects.create(mandant=self.m, name="Webshop", url="https://shop.example.test", client_id="abc")
        self.client.force_login(get_user_model().objects.create_superuser("t", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()

    def test_aufbau(self):
        r = self.client.get(reverse("shop:uebersicht"))
        for weg in ("Shops legst du", "Sicherheitsbestand", "Letzter Bestellimport", "Einstellbar unter"):
            self.assertNotContains(r, weg)
        self.assertContains(r, f'<a class="knopf leise klein" href="{reverse("shop:kategorien", args=[self.shop.pk])}">Kategorien zuordnen</a>', html=False)
        self.assertContains(r, f'<a class="knopf leise klein" href="{reverse("shop:katalog", args=[self.shop.pk])}">Katalogartikel</a>', html=False)
        self.assertContains(r, f'href="/verwaltung/shop/shop/{self.shop.pk}/change/"')
        self.assertContains(r, "Letzter Abgleich: noch nie")
        self.assertContains(r, 'class="shopaktion"', count=3)

    def test_versandliste_im_menue_unter_shop(self):
        html = self.client.get(reverse("shop:uebersicht")).content.decode()
        self.assertLess(html.index('title="Shop &amp; Online"'), html.index('title="Versandliste"'))
