"""Gruppenartikel: Komponenten behalten die Reihenfolge aus der Artikelmaske (Auswahl, Einfügen unter markierter Zeile,
Verschieben mit ▲/▼); dieselbe Reihenfolge gilt für die Unterpositionen im Beleg und die Shop-Bestandteile."""
import json
import re
from decimal import Decimal as D

from django.urls import reverse

from apps.shop.services import bestandteile
from apps.verkauf.models import Beleg, Belegart
from apps.stammdaten.models import Artikel, GruppenKomponente, Kunde

from .test_komponenten import KomponentenTest


class KomponentenReihenfolgeTest(KomponentenTest):
    def reihenfolge(self):
        return list(self.pc.komponenten.values_list("komponente__nummer", flat=True))

    def test_reihenfolge_wie_gewaehlt_und_verschoben(self):
        # Auswahl: SSD, Montage, RAM (nicht nach Nummer oder Anlage sortiert)
        self.client.post(self.url, self.daten(self.pc, komp_id=[self.ssd.pk, self.montage.pk, self.ram.pk], komp_menge=["1", "1", "2"]))
        self.assertEqual(self.reihenfolge(), ["23560", "40098", "22699"])
        # RAM nach oben verschoben
        self.client.post(self.url, self.daten(self.pc, komp_id=[self.ram.pk, self.ssd.pk, self.montage.pk], komp_menge=["2", "1", "1"]))
        self.assertEqual(self.reihenfolge(), ["22699", "23560", "40098"])
        self.assertEqual(list(self.pc.komponenten.values_list("reihenfolge", flat=True)), [1, 2, 3])

    def test_maske_zeigt_gespeicherte_reihenfolge(self):
        GruppenKomponente.objects.create(gruppe=self.pc, komponente=self.ram, reihenfolge=2)
        GruppenKomponente.objects.create(gruppe=self.pc, komponente=self.ssd, reihenfolge=1)
        r = self.client.get(self.url)
        daten = json.loads(re.search(r'id="komponenten-daten"[^>]*>(.*?)</script>', r.content.decode(), re.S).group(1))
        self.assertEqual([z["nummer"] for z in daten], ["23560", "22699"])
        self.assertContains(r, "mit ▲/▼ verschieben")

    def test_beleg_und_shop_folgen_der_reihenfolge(self):
        GruppenKomponente.objects.create(gruppe=self.pc, komponente=self.ram, reihenfolge=2)
        GruppenKomponente.objects.create(gruppe=self.pc, komponente=self.ssd, reihenfolge=1)
        kunde = Kunde.objects.create(nummer="1", name1="K", preisstufe=1)
        beleg = Beleg.objects.create(mandant=self.m, art=Belegart.ANGEBOT, kunde=kunde)
        self.client.post(reverse("verkauf:position_neu", args=[beleg.pk]), {"artikel": "23282", "menge": "1", "typ": "G"})
        kopf = beleg.positionen.get(gruppe__isnull=True)
        self.assertEqual(list(beleg.positionen.filter(gruppe=kopf).order_by("pos", "id").values_list("artikel__nummer", flat=True)),
                         ["23560", "22699"])
        self.assertLess(bestandteile(Artikel.objects.get(pk=self.pc.pk)).index("SSD"), bestandteile(self.pc).index("DDR4"))
