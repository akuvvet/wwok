"""Komponenten (Unterpositionen) einer Gruppe im Beleg mit ▲/▼ verschieben (03.12.2026). Die Reihenfolge bleibt beim
Kopieren und Weiterführen erhalten; neue Unterpositionen kommen ans Ende der Gruppe."""
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel, GruppenKomponente, Kunde, Steuersatz

from .models import Beleg, Belegart


@override_settings(SECURE_SSL_REDIRECT=False)
class UnterposVerschiebenTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.kunde = Kunde.objects.create(nummer="1", name1="K", preisstufe=1)
        st = Steuersatz.objects.create(bezeichnung="19", prozent=Decimal("19"))
        self.pc = Artikel.objects.create(nummer="PC1", typ="G", bezeichnung="Büro-PC", steuersatz=st)
        for nr, (nummer, bez) in enumerate([("CPU", "Prozessor Xq"), ("RAM", "Arbeitsspeicher Xq"), ("HDD", "Festplatte Xq")], start=1):
            a = Artikel.objects.create(nummer=nummer, bezeichnung=bez, steuersatz=st, vk1=Decimal("10"))
            GruppenKomponente.objects.create(gruppe=self.pc, komponente=a, menge=Decimal("1"), reihenfolge=nr)
        user = get_user_model().objects.create_user("t", password="x" * 14)
        self.client.force_login(user)
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        self.beleg = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=self.kunde)
        self.post(artikel="PC1", menge="1", typ="G")
        self.kopf = self.beleg.positionen.get(gruppe__isnull=True)

    def post(self, **daten):
        return self.client.post(reverse("verkauf:position_neu", args=[self.beleg.pk]), daten)

    def reihe(self, kopf=None):
        return list((kopf or self.kopf).unterpositionen.values_list("artikel__nummer", flat=True))

    def schiebe(self, nummer, richtung):
        p = self.kopf.unterpositionen.get(artikel__nummer=nummer)
        return self.client.post(reverse("verkauf:position_verschieben", args=[self.beleg.pk, p.pk]), {"richtung": richtung})

    def test_komponenten_verschieben(self):
        self.assertEqual(self.reihe(), ["CPU", "RAM", "HDD"])
        self.assertEqual(self.schiebe("HDD", "hoch").status_code, 302)
        self.assertEqual(self.reihe(), ["CPU", "HDD", "RAM"])
        self.schiebe("CPU", "runter")
        self.assertEqual(self.reihe(), ["HDD", "CPU", "RAM"])
        self.schiebe("HDD", "hoch")  # schon oben: bleibt
        self.schiebe("RAM", "runter")  # schon unten: bleibt
        self.assertEqual(self.reihe(), ["HDD", "CPU", "RAM"])
        # Anzeige im Beleg folgt der Reihenfolge, die Knöpfe stehen nur an Unterpositionen
        r = self.client.get(reverse("verkauf:beleg", args=[self.beleg.pk]))
        html = r.content.decode()
        self.assertLess(html.index("Festplatte Xq"), html.index("Prozessor Xq"))
        self.assertLess(html.index("Prozessor Xq"), html.index("Arbeitsspeicher Xq"))
        self.assertEqual(html.count('value="hoch"'), 3)

    def test_neue_unterposition_kommt_ans_ende(self):
        self.schiebe("HDD", "hoch")
        self.post(artikel="HDD", menge="1", gruppe=str(self.kopf.pk))
        self.assertEqual(self.reihe(), ["CPU", "HDD", "RAM", "HDD"])

    def test_reihenfolge_bleibt_beim_kopieren(self):
        self.schiebe("HDD", "hoch")
        self.schiebe("HDD", "hoch")
        anderer = Kunde.objects.create(nummer="2", name1="L", preisstufe=1)
        neu = self.beleg.als_angebot_kopieren(self.m, anderer)
        kopf = neu.positionen.get(gruppe__isnull=True)
        self.assertEqual(self.reihe(kopf), ["HDD", "CPU", "RAM"])

    def test_hauptposition_und_abgeschlossener_beleg(self):
        url = reverse("verkauf:position_verschieben", args=[self.beleg.pk, self.kopf.pk])
        self.assertEqual(self.client.post(url, {"richtung": "hoch"}).status_code, 404)
        with mock.patch.object(Beleg, "positionen_gesperrt", new_callable=mock.PropertyMock, return_value=True):
            r = self.schiebe("HDD", "hoch")
        self.assertEqual(r.status_code, 302)
        self.assertEqual(self.reihe(), ["CPU", "RAM", "HDD"])  # abgeschlossen: nichts verschoben
