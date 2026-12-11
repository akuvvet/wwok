"""
Lager: Bestandsbewegungen pro Mandant (Pflichtenheft Abschnitt 8, Lager).

Der Bestand ist die Summe aller Bewegungen; Bewegungen sind unveränderlich (Historie mit Datum,
Menge, Grund und Beleg). Reserviert sind Mengen aus Kundenbestellungen, die noch keinen Folgebeleg haben.
"""
from decimal import Decimal

from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

from apps.kern.models import Mandant
from apps.stammdaten.models import Artikel


class Bewegungsart(models.TextChoices):
    ANFANGSBESTAND = "AB", "Anfangsbestand"
    WARENEINGANG = "WE", "Wareneingang"
    VERKAUF = "VK", "Verkauf (Lieferschein/Rechnung)"
    RETOURE = "RT", "Kundenretoure"
    EIGENVERBRAUCH = "EV", "Eigenverbrauch"
    INVENTUR = "IN", "Inventur-Differenz"
    UMBUCHUNG = "UM", "Umbuchung zwischen Mandanten"
    WERKSTATT = "WV", "Werkstatt (Garantie-Teile)"
    KORREKTUR = "KO", "Korrektur"
    REPARATUR = "RP", "Aus Reparaturbestand"
    RUECKSENDUNG = "RL", "Rücksendung an Lieferant"


class BestandReichtNicht(ValueError):
    """Ein Abgang würde den Lagerbestand unter 0 bringen (verboten)."""


class Lagerbewegung(models.Model):
    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT, related_name="lagerbewegungen")
    artikel = models.ForeignKey(Artikel, on_delete=models.PROTECT, related_name="lagerbewegungen")
    zeitpunkt = models.DateTimeField(default=timezone.now, db_index=True)
    art = models.CharField("Grund", max_length=2, choices=Bewegungsart.choices)
    menge = models.DecimalField("Menge (+ Zugang, − Abgang)", max_digits=10, decimal_places=3)
    beleg = models.ForeignKey("verkauf.Beleg", on_delete=models.PROTECT, null=True, blank=True,
                              related_name="lagerbewegungen")
    bemerkung = models.CharField("Bemerkung", max_length=200, blank=True)
    benutzer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        verbose_name = "Lagerbewegung"
        verbose_name_plural = "Lagerbewegungen"
        ordering = ["-zeitpunkt", "-id"]
        indexes = [models.Index(fields=["mandant", "artikel"])]

    def save(self, *args, **kwargs):
        if self.pk:
            raise PermissionError("Lagerbewegungen sind unveränderlich; bitte eine Gegenbuchung erfassen.")
        if self.menge < 0:  # Der Lagerbestand darf nie unter 0 fallen
            with transaction.atomic():
                Artikel.objects.select_for_update().filter(pk=self.artikel_id).first()  # Sperre gegen gleichzeitige Abgänge
                aktuell = bestand(self.mandant, self.artikel)
                if aktuell + self.menge < 0:
                    raise BestandReichtNicht(
                        f"Lagerbestand reicht nicht: {self.artikel.nummer} – vorhanden {aktuell:f}, Abgang {-self.menge:f}.")
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError("Lagerbewegungen sind unveränderlich; bitte eine Gegenbuchung erfassen.")

    def __str__(self):
        return f"{self.artikel.nummer} {self.menge:+} ({self.get_art_display()})"


def bestand(mandant, artikel) -> Decimal:
    return Lagerbewegung.objects.filter(mandant=mandant, artikel=artikel).aggregate(
        s=models.Sum("menge"))["s"] or Decimal("0")


def reservierende_positionen(mandant, mit_wartenden=False):
    """Positionen, die Bestand reservieren: Kundenbestellungen und nicht stornierte Proforma-Rechnungen.
    Positionen ohne Haken „R“ (Position.reservieren) halten nichts fest: sie warten auf den Wareneingang."""
    from apps.verkauf.models import Belegart, Position, stornierte_proformas
    return Position.objects.filter(beleg__mandant=mandant, beleg__art__in=(Belegart.AUFTRAG, Belegart.PROFORMA),
                                   **({} if mit_wartenden else {"reservieren": True}))       .exclude(beleg__in=stornierte_proformas())


def reserviert(mandant, artikel, mit_wartenden=False) -> Decimal:
    """Offene Menge in Kundenbestellungen: bestellt minus schon in Lieferschein/Rechnung übernommen (Rückstand zählt mit).
    Eine Proforma (Vorkasse) übernimmt die Reservierung ihrer Bestellung, bis sie zur Rechnung wird oder storniert ist."""
    from apps.verkauf.models import mit_offener_menge
    # mit_wartenden (Bestellvorschlag): auch Positionen ohne Haken „R“ – sie sind Bedarf, auch wenn sie nichts festhalten
    offen = mit_offener_menge(reservierende_positionen(mandant, mit_wartenden).filter(artikel=artikel))
    return offen.filter(offen__gt=0).aggregate(s=models.Sum("offen"))["s"] or Decimal("0")


def verfuegbar(mandant, artikel) -> Decimal:
    """Bestand minus Reservierung, aber nie unter 0 (Vorgabe des Nutzers: kein Bestandswert geht ins Minus). Ist mehr
    bestellt als am Lager, ist verfügbar 0; der Rückstand steht in den Bestellungen."""
    return max(bestand(mandant, artikel) - reserviert(mandant, artikel), Decimal("0"))


def reserviert_je_artikel(mandant, artikel_ids) -> dict:
    """{artikel_id: reservierte Menge} wie reserviert(), aber für viele Artikel in einer Abfrage."""
    from apps.verkauf.models import mit_offener_menge
    offen = mit_offener_menge(reservierende_positionen(mandant).filter(artikel_id__in=list(artikel_ids)))
    return {z["artikel_id"]: z["s"] for z in offen.filter(offen__gt=0).order_by().values("artikel_id").annotate(s=models.Sum("offen"))}


class Reparaturart(models.TextChoices):
    ZUGANG = "ZU", "Zugang aus Gutschrift"
    LAGER = "LB", "In Lagerbestand umgebucht"
    AUSBUCHUNG = "AU", "Ausgebucht"


class Reparaturbewegung(models.Model):
    """Reparaturbestand: zurückgegebene Ware, getrennt vom Lagerbestand. Er ist nicht verkaufbar und zählt in keine Lagerzahl."""

    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT, related_name="reparaturbewegungen")
    artikel = models.ForeignKey(Artikel, on_delete=models.PROTECT, related_name="reparaturbewegungen")
    zeitpunkt = models.DateTimeField(default=timezone.now, db_index=True)
    art = models.CharField("Grund", max_length=2, choices=Reparaturart.choices)
    menge = models.DecimalField("Menge (+ Zugang, − Abgang)", max_digits=10, decimal_places=3)
    beleg = models.ForeignKey("verkauf.Beleg", on_delete=models.PROTECT, null=True, blank=True,
                              related_name="reparaturbewegungen")
    bemerkung = models.CharField("Bemerkung", max_length=200, blank=True)
    benutzer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)

    class Meta:
        verbose_name = "Reparaturbewegung"
        verbose_name_plural = "Reparaturbewegungen"
        ordering = ["-zeitpunkt", "-id"]
        indexes = [models.Index(fields=["mandant", "artikel"])]

    def save(self, *args, **kwargs):
        if self.pk:
            raise PermissionError("Reparaturbewegungen sind unveränderlich; bitte eine Gegenbuchung erfassen.")
        if self.menge < 0:  # Der Reparaturbestand darf wie der Lagerbestand nie unter 0 fallen
            with transaction.atomic():
                Artikel.objects.select_for_update().filter(pk=self.artikel_id).first()
                aktuell = reparaturbestand(self.mandant, self.artikel)
                if aktuell + self.menge < 0:
                    raise BestandReichtNicht(
                        f"Reparaturbestand reicht nicht: {self.artikel.nummer} – vorhanden {aktuell:f}, Abgang {-self.menge:f}.")
                super().save(*args, **kwargs)
            return
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError("Reparaturbewegungen sind unveränderlich; bitte eine Gegenbuchung erfassen.")

    def __str__(self):
        return f"{self.artikel.nummer} {self.menge:+} ({self.get_art_display()})"


def reparaturbestand(mandant, artikel) -> Decimal:
    return Reparaturbewegung.objects.filter(mandant=mandant, artikel=artikel).aggregate(
        s=models.Sum("menge"))["s"] or Decimal("0")


class Seriennummer(models.Model):
    """Seriennummer eines Artikels vom Wareneingang bis zum Verkauf (und zurück bei Retoure)."""

    IM_LAGER, VERKAUFT, ZURUECK = "lager", "verkauft", "retour"

    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT, related_name="seriennummern")
    artikel = models.ForeignKey(Artikel, on_delete=models.PROTECT, related_name="seriennummern")
    nummer = models.CharField("Seriennummer", max_length=100, db_index=True)
    status = models.CharField(max_length=8, default=IM_LAGER, choices=[(IM_LAGER, "im Lager"), (VERKAUFT, "verkauft"), (ZURUECK, "an Lieferant zurück")])
    eingang = models.DateTimeField("Wareneingang", default=timezone.now)
    eingang_bemerkung = models.CharField(max_length=200, blank=True)
    # Herkunft für Reklamationen: der Wareneingang nennt den Lieferanten (bleibt bei Retoure und Umbuchung erhalten)
    wareneingang = models.ForeignKey("einkauf.Wareneingang", on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="seriennummern_im_eingang", verbose_name="Wareneingang (Herkunft)")
    position = models.ForeignKey("verkauf.Position", on_delete=models.SET_NULL, null=True, blank=True,
                                 related_name="seriennummern")

    class Meta:
        verbose_name = "Seriennummer"
        verbose_name_plural = "Seriennummern"
        ordering = ["artikel", "nummer"]
        constraints = [models.UniqueConstraint(fields=["mandant", "artikel", "nummer"], name="seriennummer_eindeutig")]

    def __str__(self):
        return f"{self.artikel.nummer} SN {self.nummer}"


def gruppen_verfuegbar(mandant, gruppe):
    """Wie viele Gruppen sich aus dem verfügbaren Bestand der Lagerkomponenten (Typ A) bilden lassen."""
    mengen = []
    for k in gruppe.komponenten.select_related("komponente"):
        if k.komponente is None or k.komponente.typ != "A" or not k.menge:  # P-Komponenten (Komplettsystem) haben kein eigenes Lager
            continue
        mengen.append((verfuegbar(mandant, k.komponente) / k.menge).to_integral_value(rounding="ROUND_FLOOR"))
    return min(mengen) if mengen else None
