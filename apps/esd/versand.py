"""ESD-Keys per E-Mail: von Hand (views.mail) und automatisch nach dem Abschluss der Rechnung (Entscheidung des Inhabers
24.12.2026). Dass gesendet wurde, steht im unveränderlichen Mailprotokoll (verkauf.MailVersand, Bezug „ESD-Keys“).

Automatisch geht nur raus, was eindeutig ist: alle Keys vollständig zugeordnet, Empfängeradresse vorhanden, noch nicht
gesendet und bei Vorkasse (oder ohne Zahlungsbedingung) bereits bezahlt. Sonst bleibt es beim Handknopf, mit Meldung."""
import logging
from decimal import Decimal

from django.contrib import messages
from django.db import transaction

from apps.verkauf.mail import MailFehler, ausfuellen, platzhalter, senden_an
from apps.verkauf.models import Belegart, Mailart, MailVersand

from . import services

BEZUG = "ESD-Keys"  # Kennzeichen im Mailprotokoll
VORAUS_WOERTER = ("vorkasse", "vorauskasse", "nachnahme")  # auch ohne Haken „Vorkasse“ an der Zahlungsbedingung
CENT = Decimal("0.01")
logger = logging.getLogger(__name__)


def empfaenger(beleg) -> str:
    ap = beleg.ansprechpartner
    return (ap.email if ap and ap.email else beleg.kunde.email) or ""


def mail_fuer(beleg, gruppen):
    """Betreff und Text aus der Mailvorlage „Lizenzschlüssel“; gruppen wie services.keys_text."""
    zeilen = "\n".join(f"{name}:\n  " + "\n  ".join(keys) for name, keys in gruppen)
    return ausfuellen(beleg.mandant, Mailart.ESD, {**platzhalter(beleg), "keys": zeilen})


def _esd_positionen(beleg) -> list:
    return [p for p in beleg.positionen.select_related("artikel") if p.artikel_id and p.artikel.esd_key and int(p.menge) > 0]


def unvollstaendig(beleg) -> list:
    """ESD-Positionen, bei denen die zugeordneten Keys nicht genau zur Menge passen: [(Position, vorhanden)]."""
    vergaben = list(services.vergaben_zum_beleg(beleg))
    abweichend = []
    for p in _esd_positionen(beleg):
        n = sum(1 for v in vergaben if v.position_id in (p.pk, p.quellposition_id))
        if n != int(p.menge):
            abweichend.append((p, n))
    return abweichend


def zahlung_ausstehend(beleg) -> bool:
    """Bei Vorkasse/Nachnahme – und im Zweifel ohne Zahlungsbedingung – gibt es Keys erst nach der Zahlung."""
    zb = beleg.zahlungsbedingung
    if zb is not None and not zb.vorkasse and not any(w in zb.bezeichnung.casefold() for w in VORAUS_WOERTER):
        return False
    from apps.finanzen.services import offen
    return offen(beleg) > 0


def keys_im_pdf_zurueckhalten(beleg) -> bool:
    """Entscheidung des Inhabers 24.12.2026: Bei Vorkasse stehen die Keys erst nach dem Zahlungseingang im PDF – in der
    Rechnung und im Lieferschein. Gilt nur bei ausdrücklicher Vorkasse (Haken oder Bezeichnung der Zahlungsbedingung);
    ohne Zahlungsbedingung bleibt es wie bisher."""
    zb = beleg.zahlungsbedingung
    if zb is None or beleg.art not in (Belegart.RECHNUNG, Belegart.LIEFERSCHEIN, Belegart.NACHLIEFERSCHEIN):
        return False
    if not zb.vorkasse and not any(w in zb.bezeichnung.casefold() for w in VORAUS_WOERTER):
        return False
    if beleg.art == Belegart.RECHNUNG:
        return not _ausgeglichen(beleg)
    return not _lieferschein_bezahlt(beleg)


def _ausgeglichen(rechnung) -> bool:
    from apps.finanzen.services import offen
    return rechnung.abgeschlossen and offen(rechnung) < CENT


def _lieferschein_bezahlt(lieferschein) -> bool:
    """Bezahlt ist ein Lieferschein über seine Rechnung(en) – alle ausgeglichen – oder, solange es keine gibt, über eine
    bezahlte Proforma bzw. Rechnung der Bestellung."""
    from apps.finanzen.anzahlung import proforma_offen
    from apps.verkauf.models import Beleg
    rechnungen = {r.pk: r for r in lieferschein.rechnungen.all()}
    rechnungen.update({r.pk: r for r in lieferschein.folgebelege.filter(art=Belegart.RECHNUNG)})
    if rechnungen:
        return all(_ausgeglichen(r) for r in rechnungen.values())
    auftrag = lieferschein.vorgaenger
    if auftrag is None or auftrag.art != Belegart.AUFTRAG:
        return False
    for folge in Beleg.objects.filter(vorgaenger=auftrag, art__in=(Belegart.PROFORMA, Belegart.RECHNUNG), abgeschlossen=True):
        if folge.art == Belegart.RECHNUNG:
            if _ausgeglichen(folge):
                return True
        elif folge.proforma_storno is None:
            rechnung = folge.proforma_rechnung
            if _ausgeglichen(rechnung) if rechnung else proforma_offen(folge) < CENT:
                return True
    return False


def schon_gesendet(beleg) -> bool:
    """Für diesen Beleg erfolgreich gemailt – oder alle seine Keys schon mit dem Lieferschein."""
    gesendet = MailVersand.objects.filter(bezug=BEZUG, erfolgreich=True)
    if gesendet.filter(beleg=beleg).exists():
        return True
    belege = {v.beleg_id for v in services.vergaben_zum_beleg(beleg)}
    return bool(belege) and belege <= set(gesendet.filter(beleg_id__in=belege).values_list("beleg_id", flat=True))


def automatik_faellig(beleg) -> bool:
    """Würde der Abschluss dieses Belegs die Keys von selbst mailen wollen?"""
    return beleg.art == Belegart.RECHNUNG and beleg.mandant.esd_mail_automatisch and bool(_esd_positionen(beleg))


def nach_abschluss(beleg, benutzer=None):
    """Aus Beleg.abschliessen: gesendet wird erst nach dem Commit; ein Mailfehler darf den Abschluss nie verhindern.
    beleg.esd_automatik = False (Sammellauf an der Mailgrenze) unterdrückt das Senden für diesen Abschluss."""
    if not getattr(beleg, "esd_automatik", True) or not automatik_faellig(beleg):
        return
    transaction.on_commit(lambda: automatisch_senden(beleg, benutzer), robust=True)


def automatisch_senden(beleg, benutzer=None):
    """Ergebnis steht in beleg.esd_mail als (Stufe, Text) für die Meldung der Maske; None = nichts zu tun."""
    beleg.esd_mail = None
    nachholen = " Bitte unter ESD-Keys von Hand senden."
    try:
        if schon_gesendet(beleg):
            return
        if unvollstaendig(beleg):
            beleg.esd_mail = ("warning", f"ESD-Keys zu {beleg.nummer} nicht automatisch gemailt: Die Keys sind nicht vollständig "
                                         "zugeordnet." + nachholen)
        elif zahlung_ausstehend(beleg):
            beleg.esd_mail = ("warning", f"ESD-Keys zu {beleg.nummer} nicht automatisch gemailt: Vorkasse bzw. Zahlungsbedingung "
                                         "unklar und noch nicht bezahlt." + nachholen)
        elif not empfaenger(beleg):
            beleg.esd_mail = ("warning", f"ESD-Keys zu {beleg.nummer} nicht gemailt: keine E-Mail-Adresse." + nachholen)
        else:
            betreff, text = mail_fuer(beleg, services.keys_text(beleg))
            protokoll = senden_an(beleg.mandant, empfaenger(beleg), betreff, text, beleg=beleg, bezug=BEZUG, benutzer=benutzer)
            beleg.esd_mail = ("success", f"ESD-Keys zu {beleg.nummer} an {protokoll.an} gesendet.")
    except MailFehler as fehler:
        beleg.esd_mail = ("error", f"ESD-Keys zu {beleg.nummer} nicht gemailt: {fehler}" + nachholen)
    except Exception:  # der Beleg ist schon abgeschlossen: nur melden, nie eine Fehlerseite
        logger.exception("ESD-Mail zu Beleg %s fehlgeschlagen", beleg.pk)
        beleg.esd_mail = ("error", f"ESD-Keys zu {beleg.nummer} nicht gemailt: unerwarteter Fehler." + nachholen)


def meldung_zeigen(request, beleg):
    if getattr(beleg, "esd_mail", None):
        stufe, text = beleg.esd_mail
        getattr(messages, stufe)(request, text)
