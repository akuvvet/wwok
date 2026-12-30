"""Angebote nachfassen (Wunsch des Inhabers 24.12.2026): WaWOK stellt liegengebliebene Angebote zusammen, gesendet wird nur auf
Klick. Dass nachgefasst oder abgewinkt wurde, steht im unveränderlichen Mailprotokoll (verkauf.MailVersand).

Ein in eine Bestellung umgewandeltes Angebot ist derselbe Datensatz mit anderer Belegart und fällt damit von selbst heraus;
Kopien bzw. Teilübernahmen erkennt man am Folgebeleg."""
from django.db import transaction
from django.db.models import OuterRef, Q, Subquery
from django.utils import timezone

from .mail import MailFehler, ausfuellen, platzhalter, senden_an
from .models import Beleg, Belegart, Mailart, MailVersand
from .zugferd import beleg_pdf_mit_xml

NACHFASS_TAGE = 7  # so viele Tage nach dem Versand (sonst dem Abschluss) erscheint das Angebot in der Liste
BEZUG = "Angebot nachfassen"  # Kennzeichen im Mailprotokoll: je Angebot nur eine erfolgreiche Nachfassmail
NICHT = "Nicht nachfassen:"  # + Beleg-ID; ohne Verweis auf den Beleg, sonst ließe er sich nicht mehr löschen
WEITERGEFUEHRT = (Belegart.AUFTRAG, Belegart.LIEFERSCHEIN, Belegart.RECHNUNG, Belegart.PROFORMA)


def empfaenger(beleg) -> str:
    ap = beleg.ansprechpartner
    return (ap.email if ap and ap.email else beleg.kunde.email) or ""


def _erledigt(mandant) -> set:
    bezuege = MailVersand.objects.filter(mandant=mandant, bezug__startswith=NICHT).values_list("bezug", flat=True)
    return {int(b[len(NICHT):]) for b in bezuege if b[len(NICHT):].isdigit()}


def kandidaten(mandant, heute=None) -> list:
    """Abgeschlossene, gültige Angebote ohne Folgebeleg, seit NACHFASS_TAGE draußen, weder nachgefasst noch abgewinkt.
    Zeilen mit „beleg“, „stand“, „alter“ (Tage) und „an“ (leer = keine E-Mail-Adresse); älteste zuerst."""
    heute = heute or timezone.localdate()
    gesendet = MailVersand.objects.filter(beleg=OuterRef("pk"), erfolgreich=True)
    belege = Beleg.objects.filter(mandant=mandant, art=Belegart.ANGEBOT, abgeschlossen=True, vorlaeufig=False,
                                  kunde__gesperrt=False, kunde__anonymisiert=False) \
        .filter(Q(gueltig_bis__isnull=True) | Q(gueltig_bis__gte=heute)) \
        .exclude(pk__in=Beleg.objects.filter(art__in=WEITERGEFUEHRT, vorgaenger__isnull=False).values("vorgaenger_id")) \
        .exclude(pk__in=MailVersand.objects.filter(bezug=BEZUG, erfolgreich=True, beleg__isnull=False).values("beleg_id")) \
        .exclude(pk__in=_erledigt(mandant)) \
        .annotate(verschickt=Subquery(gesendet.filter(bezug="").order_by("-zeitpunkt").values("zeitpunkt")[:1])) \
        .select_related("mandant", "kunde", "ansprechpartner", "ansprechpartner__anrede")
    zeilen = []
    for b in belege:
        zeitpunkt = b.verschickt or b.abgeschlossen_am
        stand = timezone.localdate(zeitpunkt) if zeitpunkt else b.belegdatum
        alter = (heute - stand).days
        if alter >= NACHFASS_TAGE:
            zeilen.append({"beleg": b, "stand": stand, "alter": alter, "verschickt": bool(b.verschickt), "an": empfaenger(b)})
    return sorted(zeilen, key=lambda z: (z["stand"], z["beleg"].pk))


def mail_fuer(beleg):
    """Betreff und Text aus der Mailvorlage „Angebot nachfassen“."""
    return ausfuellen(beleg.mandant, Mailart.NACHFASSEN, {**platzhalter(beleg), "downloads": ""})  # noch nichts gekauft


def nachfassen(zeile, benutzer=None) -> bool:
    """Schickt die Nachfassmail mit dem Angebot als PDF. False: inzwischen schon erledigt (nichts gesendet)."""
    beleg, fehler = zeile["beleg"], None
    with transaction.atomic():
        art = Beleg.objects.select_for_update().values_list("art", flat=True).get(pk=beleg.pk)  # Sperre gegen Doppelsenden
        if art != Belegart.ANGEBOT or beleg.pk in _erledigt(beleg.mandant) \
                or MailVersand.objects.filter(beleg=beleg, bezug=BEZUG, erfolgreich=True).exists():
            return False
        betreff, text = mail_fuer(beleg)
        pdf, _ = beleg_pdf_mit_xml(beleg)
        try:
            senden_an(beleg.mandant, zeile["an"], betreff, text, pdf, f"{beleg.nummer}.pdf", beleg=beleg, bezug=BEZUG,
                      benutzer=benutzer)
        except MailFehler as e:  # erst nach der Transaktion weiterreichen, sonst ginge der Protokolleintrag verloren
            fehler = e
    if fehler:
        raise fehler
    return True


@transaction.atomic
def nicht_nachfassen(beleg, benutzer=None):
    if beleg.art != Belegart.ANGEBOT or not beleg.abgeschlossen:
        raise ValueError("Nachgefasst wird nur bei abgeschlossenen Angeboten.")
    Beleg.objects.select_for_update().get(pk=beleg.pk)
    if beleg.pk in _erledigt(beleg.mandant):
        return
    MailVersand.objects.create(mandant=beleg.mandant, bezug=f"{NICHT}{beleg.pk}", an="–", erfolgreich=True,
                               betreff=f"Nicht nachfassen: {beleg.nummer}", text="", benutzer=benutzer)
