"""
Lager: Bestandsbewegungen pro Mandant (Pflichtenheft Abschnitt 8, Lager).

Der Bestand ist die Summe aller Bewegungen; Bewegungen sind unveränderlich (Historie mit Datum,
Menge, Grund und Beleg). Reserviert sind Mengen aus Kundenbestellungen, die noch keinen Folgebeleg haben.
"""
import logging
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
    qs = Position.objects.filter(beleg__mandant=mandant, beleg__art__in=(Belegart.AUFTRAG, Belegart.PROFORMA),
                                 **({} if mit_wartenden else {"reservieren": True})).exclude(beleg__in=stornierte_proformas())
    # Gruppen „alles oder nichts“: Komponenten einer wartenden Gruppe halten nichts fest (Bedarf bleiben sie für den Bestellvorschlag)
    return qs if mit_wartenden else qs.exclude(gruppe__gruppe_wartet=True)


def gruppen_reservierung(mandant) -> int:
    """Gruppen in Bestellungen/Proformas reservieren „alles oder nichts“ (Entscheidung des Nutzers 14.12.2026): Solange eine
    Komponente fehlt, hält keine Komponente der Gruppe Bestand fest (z. B. bleibt Windows für andere Kunden frei); sind alle
    verfügbar, reservieren alle zusammen. Reihenfolge: ältere Bestellung zuerst. Einzelpositionen reservieren wie bisher und gehen
    vor. Komponenten aus der Preisliste (P) haben keinen Lagerbestand und zählen als fehlend; ohne Haken „R“ zählt eine Komponente
    nicht mit (von Hand gewinnt). Setzt gruppe_wartet/gruppe_fehlt am Gruppenkopf; Rückgabe: Anzahl geänderter Gruppen."""
    from apps.verkauf.models import Belegart, Position, mit_offener_menge, stornierte_proformas
    basis = Position.objects.filter(beleg__mandant=mandant, beleg__art__in=(Belegart.AUFTRAG, Belegart.PROFORMA)) \
        .exclude(beleg__in=stornierte_proformas())
    koepfe = list(basis.filter(gruppe__isnull=True, unterpositionen__isnull=False).distinct()
                  .select_related("beleg").order_by("beleg__belegdatum", "beleg_id", "pos", "pk"))
    if not koepfe:
        return 0
    unter = {}
    for u in mit_offener_menge(basis.filter(gruppe__in=koepfe)).select_related("artikel").order_by("unterpos", "pk"):
        unter.setdefault(u.gruppe_id, []).append(u)
    artikel_ids = {u.artikel_id for liste in unter.values() for u in liste if u.artikel_id and u.artikel.typ == "A"}
    einzeln = mit_offener_menge(basis.filter(gruppe__isnull=True, reservieren=True, artikel_id__in=artikel_ids))
    vorweg = {z["artikel_id"]: z["s"] for z in einzeln.filter(offen__gt=0).order_by().values("artikel_id").annotate(s=models.Sum("offen"))}
    frei = {}
    for a in Artikel.objects.filter(pk__in=artikel_ids):
        frei[a.pk] = bestand(mandant, a) - (vorweg.get(a.pk) or Decimal("0"))
    geaendert = 0
    for kopf in koepfe:
        bedarf, fehlt, namen = {}, [], {}
        for u in unter.get(kopf.pk, []):
            if u.offen <= 0 or not u.reservieren:
                continue
            if u.artikel_id is None:
                if u.preisliste_artikel_id:  # Preislistenartikel: noch nicht eingegangen
                    fehlt.append(u.bezeichnung)
                continue
            if u.artikel.typ != "A":  # Leistungen u. a. ohne Lager
                continue
            bedarf[u.artikel_id] = bedarf.get(u.artikel_id, Decimal("0")) + u.offen
            namen.setdefault(u.artikel_id, u.bezeichnung)
        fehlt += [namen[a] for a, menge in bedarf.items() if frei.get(a, Decimal("0")) < menge]
        if not fehlt:
            for a, menge in bedarf.items():
                frei[a] -= menge
        wartet, text = bool(fehlt), ", ".join(fehlt)[:255]
        if kopf.gruppe_wartet != wartet or kopf.gruppe_fehlt != text:
            Position.objects.filter(pk=kopf.pk).update(gruppe_wartet=wartet, gruppe_fehlt=text)  # ohne Signale/Neuberechnung
            geaendert += 1
    return geaendert


def gruppen_reservierung_vormerken(mandant_id):
    """Nach Lagerbewegung oder Änderung einer Bestellung: einmal je Mandant am Ende der Transaktion neu verteilen
    (schon vorgemerkt = steht noch in der Liste der on_commit-Aufrufe; ein Rollback entfernt ihn dort mit)."""
    if not mandant_id:
        return
    verbindung = transaction.get_connection()
    if any(getattr(eintrag[1], "wwok_gruppen_mandant", None) == mandant_id and not getattr(eintrag[1], "wwok_erledigt", False)
           for eintrag in verbindung.run_on_commit):
        return

    def ausfuehren():
        ausfuehren.wwok_erledigt = True
        try:
            m = Mandant.objects.filter(pk=mandant_id).first()
            if m is not None:
                gruppen_reservierung(m)
        except Exception:  # noqa: BLE001 – darf das Speichern nie stören; der Shop-Takt und die Bestellansicht holen es nach
            logging.getLogger(__name__).exception("Gruppen-Reservierung für Mandant %s fehlgeschlagen", mandant_id)
    ausfuehren.wwok_gruppen_mandant = mandant_id
    transaction.on_commit(ausfuehren)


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


class Zaehlung(models.Model):
    """Am Handy gezählte, noch nicht gebuchte Menge (Auftrag 24.12.2026): eine Zeile je Mandant und Artikel, jeder Scan addiert –
    so zählen mehrere Geräte gleichzeitig. Gebucht wird erst über „Differenzen buchen“ (services.inventur_abschliessen), danach
    verschwindet die Zeile; der Nachweis ist die Lagerbewegung. Kein Bestand."""

    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT, related_name="zaehlungen")
    artikel = models.ForeignKey(Artikel, on_delete=models.CASCADE, related_name="zaehlungen")
    menge = models.DecimalField("gezählt", max_digits=10, decimal_places=3, default=Decimal("0"))
    # Bestand bei der ersten Zählung: weicht er beim Buchen ab, wurde während des Zählens gebucht (wie in der Zählliste)
    soll = models.DecimalField("Soll bei Zählbeginn", max_digits=10, decimal_places=3, default=Decimal("0"))
    benutzer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    geaendert_am = models.DateTimeField("zuletzt gezählt", auto_now=True)

    class Meta:
        verbose_name = "Zählung"
        verbose_name_plural = "Zählungen"
        ordering = ["-geaendert_am", "-id"]
        constraints = [models.UniqueConstraint(fields=["mandant", "artikel"], name="zaehlung_eindeutig")]

    def __str__(self):
        return f"{self.artikel.nummer}: {self.menge:f} gezählt"


def gruppen_verfuegbar(mandant, gruppe):
    """Wie viele Gruppen sich aus dem verfügbaren Bestand der Lagerkomponenten (Typ A) bilden lassen.
    PC-Systeme (mit Preislistenteilen): der kleinste Bestand der Lieferantenartikel, eigene Artikel wie Windows zählen nicht
    (Wunsch des Nutzers 17.12.2026: Gehäuse 20, … Grafikkarte 6 → System 6)."""
    from apps.stammdaten.systeme import lieferbar
    beim_lieferanten = lieferbar(gruppe)
    if beim_lieferanten is not None:
        return beim_lieferanten
    mengen = []
    for k in gruppe.komponenten.select_related("komponente"):
        if k.komponente is None or k.komponente.typ != "A" or not k.menge:  # P-Komponenten (Komplettsystem) haben kein eigenes Lager
            continue
        mengen.append((verfuegbar(mandant, k.komponente) / k.menge).to_integral_value(rounding="ROUND_FLOOR"))
    return min(mengen) if mengen else None
