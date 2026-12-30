"""Freundliche Zahlungserinnerung vor der ersten Mahnung (Wunsch des Inhabers 24.12.2026): WaWOK stellt die fälligen Rechnungen
zusammen, gesendet wird nur auf Klick. Dass erinnert wurde, steht im unveränderlichen Mailprotokoll (verkauf.MailVersand)."""
from django.db import models, transaction
from django.utils import timezone

from apps.verkauf.mail import MailFehler, ausfuellen, platzhalter, senden_an
from apps.verkauf.models import Beleg, Mailart, MailVersand
from apps.verkauf.zugferd import beleg_pdf_mit_xml

from . import services
from .mahnversand import empfaenger_beleg
from .models import Lastschrift, Mahnung

ERINNERUNG_TAGE = 3  # so viele Tage nach der Fälligkeit erscheint die Rechnung in der Liste
BEZUG = "Zahlungserinnerung"  # Kennzeichen im Mailprotokoll: je Rechnung nur eine erfolgreiche Erinnerung


def _gesendete():
    return MailVersand.objects.filter(bezug=BEZUG, erfolgreich=True)


def kandidaten(mandant) -> list:
    """Offene Rechnungen, seit ERINNERUNG_TAGE fällig, weder gemahnt noch erinnert noch per Lastschrift eingezogen;
    Lastschriftkunden nie (Vorgabe des Nutzers 24.12.2026).
    Zeilen wie services.offene_rechnungen, zusätzlich „an“ (leer = keine E-Mail-Adresse); älteste Fälligkeit zuerst."""
    je_beleg = {"beleg": models.OuterRef("pk")}
    belege = services._rechnungen_mit_summen(mandant).exclude(kunde__lastschrift=True) \
        .exclude(models.Exists(Lastschrift.objects.filter(aufgehoben=False, **je_beleg))) \
        .exclude(models.Exists(Mahnung.objects.filter(**je_beleg))) \
        .exclude(models.Exists(_gesendete().filter(**je_beleg))) \
        .select_related("mandant", "ansprechpartner", "ansprechpartner__anrede")
    zeilen = [z for z in services.offene_rechnungen_zeilen(belege) if z["offen"] > 0 and z["ueberfaellig"] >= ERINNERUNG_TAGE]
    for z in zeilen:
        z["an"] = empfaenger_beleg(z["beleg"])
    return sorted(zeilen, key=lambda z: (z["faellig"], z["beleg"].pk))


def mail_fuer(zeile):
    """Betreff und Text aus der Mailvorlage „Zahlungserinnerung“."""
    beleg = zeile["beleg"]
    return ausfuellen(beleg.mandant, Mailart.ZAHLUNGSERINNERUNG, {
        **platzhalter(beleg), "offen": f"{zeile['offen']:.2f}".replace(".", ","),
        "downloads": ""})  # keine Download-Links, solange die Rechnung offen ist


def erinnern(zeile, benutzer=None) -> bool:
    """Schickt die Erinnerung mit der Rechnung als PDF. False: inzwischen schon erinnert oder gemahnt (nichts gesendet)."""
    beleg, fehler = zeile["beleg"], None
    with transaction.atomic():
        Beleg.objects.select_for_update().get(pk=beleg.pk)  # Sperre gegen gleichzeitiges Doppelsenden
        if _gesendete().filter(beleg=beleg).exists() or Mahnung.objects.filter(beleg=beleg).exists():
            return False
        betreff, text = mail_fuer(zeile)
        pdf, _ = beleg_pdf_mit_xml(beleg)
        try:
            senden_an(beleg.mandant, zeile["an"], betreff, text, pdf, f"{beleg.nummer}.pdf", beleg=beleg, bezug=BEZUG,
                      benutzer=benutzer)
        except MailFehler as e:  # erst nach der Transaktion weiterreichen, sonst ginge der Protokolleintrag verloren
            fehler = e
    if fehler:
        raise fehler
    return True
