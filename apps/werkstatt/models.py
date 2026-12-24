"""
Werkstatt (Pflichtenheft Abschnitt 11): Geräteannahme, Status mit Statusmail, Teile und Arbeitszeit,
Rechnung oder Garantie, Übergang in die Lieferanten-RMA.
"""
import secrets
import uuid
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone

from apps.kern.models import Mandant, Zeitstempel
from apps.stammdaten.models import Artikel, Kunde

KV_STEUER = Decimal("19")  # Regelsteuersatz für den Endbetrag des Kostenvoranschlags (wie Arbeitszeit ohne Artikel)

from .speicher import foto_speicher


def neues_token() -> str:
    """Nicht erratbares Token für die öffentliche Statusseite."""
    return secrets.token_urlsafe(32)


class Status(models.TextChoices):
    ANGENOMMEN = "angenommen", "angenommen"
    IN_REPARATUR = "in_reparatur", "in Reparatur"
    WARTET = "wartet", "wartet auf Teile/Rückmeldung"
    FERTIG = "fertig", "fertig – abholbereit"
    ABGEHOLT = "abgeholt", "abgeholt/ausgeliefert"
    RMA = "rma", "in Lieferanten-RMA"
    STORNIERT = "storniert", "storniert"


STATUS_MIT_MAIL = {Status.ANGENOMMEN, Status.IN_REPARATUR, Status.FERTIG}


class Freigabe(models.TextChoices):
    """Freigabe des Kostenvoranschlags durch den Kunden; wird intern eingetragen, nie über den Statuslink."""
    OFFEN = "offen", "offen"
    FREIGEGEBEN = "freigegeben", "freigegeben"
    ABGELEHNT = "abgelehnt", "abgelehnt"


BEENDET = (Status.ABGEHOLT, Status.STORNIERT)


class Reparatur(Zeitstempel):
    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT, related_name="reparaturen")
    nummer = models.CharField("Auftragsnummer", max_length=20, db_index=True)
    kunde = models.ForeignKey(Kunde, on_delete=models.PROTECT, related_name="reparaturen")
    geraet = models.CharField("Gerät", max_length=200)
    artikel = models.ForeignKey(Artikel, on_delete=models.SET_NULL, null=True, blank=True)
    seriennummer = models.CharField("Seriennummer", max_length=100, blank=True, db_index=True)
    fehler = models.TextField("Fehlerbeschreibung")
    zubehoer = models.CharField("mitgegebenes Zubehör", max_length=200, blank=True)
    status = models.CharField("Status", max_length=12, choices=Status.choices, default=Status.ANGENOMMEN, db_index=True)
    garantie = models.BooleanField("Garantiefall (keine Rechnung)", default=False)
    angenommen_am = models.DateField("angenommen am", default=timezone.localdate)
    fertig_am = models.DateField("fertig am", null=True, blank=True)
    abgeholt_am = models.DateField("abgeholt am", null=True, blank=True)
    interne_notiz = models.TextField("interne Notiz", blank=True)
    rechnung = models.ForeignKey("verkauf.Beleg", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    teile_gebucht = models.BooleanField("Teile aus Lager gebucht (Garantie)", default=False, editable=False)
    angenommen_von = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name="+")
    status_am = models.DateField("Status seit", null=True, blank=True, editable=False)
    status_token = models.CharField("Statuslink-Token", max_length=64, unique=True, default=neues_token, editable=False)
    kv_betrag = models.DecimalField("Kostenvoranschlag netto", max_digits=12, decimal_places=2, null=True, blank=True)
    kv_datum = models.DateField("Kostenvoranschlag vom", null=True, blank=True)
    kv_freigabe = models.CharField("Freigabe durch den Kunden", max_length=12, choices=Freigabe.choices, blank=True)
    kv_freigabe_am = models.DateField("Freigabe-Datum", null=True, blank=True)
    kv_notiz = models.CharField("Notiz zur Freigabe", max_length=200, blank=True)

    class Meta:
        verbose_name = "Reparatur"
        verbose_name_plural = "Reparaturen"
        ordering = ["-angenommen_am", "-id"]
        constraints = [models.UniqueConstraint(fields=["mandant", "nummer"], name="reparatur_nummer_eindeutig")]

    def __str__(self):
        return f"{self.nummer} {self.geraet}"

    def save(self, *args, **kwargs):
        """Hält fest, seit wann der Status gilt – auch wenn ihn ein anderer Weg setzt (z. B. Übergang in die RMA)."""
        if self._state.adding:
            self.status_am = self.status_am or self.angenommen_am
        else:
            alt = Reparatur.objects.filter(pk=self.pk).values_list("status", flat=True).first()
            if alt is not None and alt != self.status:
                self.status_am = timezone.localdate()
                if kwargs.get("update_fields") is not None:
                    kwargs["update_fields"] = {*kwargs["update_fields"], "status_am"}
        super().save(*args, **kwargs)

    @property
    def offen(self) -> bool:
        return self.status not in BEENDET

    @property
    def kv_brutto(self):
        """Endbetrag des Kostenvoranschlags inkl. MwSt. (Wunsch des Nutzers 24.12.2026); erfasst wird netto."""
        if self.kv_betrag is None:
            return None
        return (self.kv_betrag * (100 + KV_STEUER) / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    @property
    def wartet_auf_freigabe(self) -> bool:
        return self.offen and self.kv_freigabe == Freigabe.OFFEN

    @property
    def status_datum(self):
        """Datum zum aktuellen Status; ältere Aufträge ohne „Status seit“ nur, wo ein eigenes Datum vorliegt."""
        return self.status_am or {Status.ANGENOMMEN: self.angenommen_am, Status.FERTIG: self.fertig_am,
                                  Status.ABGEHOLT: self.abgeholt_am}.get(self.status)

    @property
    def summe_netto(self) -> Decimal:
        return sum((p.netto for p in self.positionen.all()), Decimal("0"))


class ReparaturPosition(Zeitstempel):
    TEIL, ARBEIT = "T", "A"

    reparatur = models.ForeignKey(Reparatur, on_delete=models.CASCADE, related_name="positionen")
    art = models.CharField("Art", max_length=1, choices=[(TEIL, "Teil"), (ARBEIT, "Arbeitszeit")])
    artikel = models.ForeignKey(Artikel, on_delete=models.PROTECT, null=True, blank=True)
    bezeichnung = models.CharField("Bezeichnung", max_length=255)
    menge = models.DecimalField("Menge / Stunden", max_digits=10, decimal_places=3, default=Decimal("1"))
    einzelpreis = models.DecimalField("Preis netto", max_digits=12, decimal_places=2)
    steuer_prozent = models.DecimalField("Steuer %", max_digits=5, decimal_places=2, default=Decimal("19"))

    class Meta:
        verbose_name = "Reparaturposition"
        verbose_name_plural = "Reparaturpositionen"
        ordering = ["id"]

    @property
    def netto(self) -> Decimal:
        return (self.menge * self.einzelpreis).quantize(Decimal("0.01"))

    def __str__(self):
        return self.bezeichnung


def foto_pfad(instanz, dateiname):
    """Eindeutiger Dateiname unter PRIVAT_ROOT/werkstatt/<reparatur-id>/ (gespeichert wird immer JPG)."""
    return f"werkstatt/{instanz.reparatur_id}/{uuid.uuid4().hex}.jpg"


def foto_vorschau_pfad(instanz, dateiname):
    return f"werkstatt/{instanz.reparatur_id}/vorschau/{uuid.uuid4().hex}.jpg"


class ReparaturFoto(Zeitstempel):
    """Foto zum Zustand des Geräts, nur intern (Anlegen über services.foto_speichern)."""

    reparatur = models.ForeignKey(Reparatur, on_delete=models.CASCADE, related_name="fotos")
    bild = models.ImageField("Foto", upload_to=foto_pfad, storage=foto_speicher, max_length=255)
    vorschau = models.ImageField("Vorschaubild", upload_to=foto_vorschau_pfad, storage=foto_speicher, max_length=255,
                                 editable=False)
    hochgeladen_von = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                        related_name="+")

    class Meta:
        verbose_name = "Reparaturfoto"
        verbose_name_plural = "Reparaturfotos"
        ordering = ["id"]

    def __str__(self):
        return f"Foto {self.pk} zu {self.reparatur_id}"


@receiver(post_delete, sender=ReparaturFoto)
def _foto_dateien_entfernen(sender, instance, **kwargs):
    """Dateien erst nach dem Abschluss der Transaktion löschen (gilt auch, wenn die Reparatur gelöscht wird)."""
    dateien = [(d.storage, d.name) for d in (instance.bild, instance.vorschau) if d]
    transaction.on_commit(lambda: [speicher.delete(name) for speicher, name in dateien])
