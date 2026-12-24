"""Sammellauf „Fällige Abo-Bestellungen abrechnen“ (Wunsch des Inhabers 24.12.2026): je Bestellung der normale Weg
Bestellung → Lieferschein → Rechnung über die vorhandenen Funktionen des Belegs. Alle Fachregeln gelten; reicht etwas nicht,
wird diese eine Bestellung übersprungen und gemeldet. Jede Bestellung läuft in ihrer eigenen Transaktion. Der Lauf arbeitet in
Abschnitten (Zeitgrenze des Servers); sein Stand ist JSON-fähig und liegt in der Sitzung."""
import logging
from datetime import timedelta

from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.esd import versand as esd_versand
from apps.kern.zeitlimit import ABSCHNITT, Zeitlimit
from apps.lager.models import BestandReichtNicht

from .mail import SAMMELVERSAND_MAX, MailFehler, beleg_senden, vorschlag
from .models import Beleg, BelegGesperrt, Belegart, MailVersand

logger = logging.getLogger(__name__)

NICHT_GEMAILT_TAGE = 14  # so lange erinnert die Abo-Seite an erstellte, aber noch nicht gemailte Rechnungen
UNTERBROCHEN = "Unterbrochen – bitte am Beleg prüfen, ob die Rechnung erstellt wurde."


def _engpass_text(engpaesse) -> str:
    return "Nicht lieferbar: " + "; ".join(
        f"{e['position'].bezeichnung} (bestellt {e['bestellt']:f}, verfügbar {e['verfuegbar']:f})" for e in engpaesse)


def _hinderung(beleg) -> str:
    """Grund für die Vorschau, warum sich die Bestellung gerade nicht abrechnen lässt; leer = nichts bekannt."""
    if beleg.art != Belegart.AUFTRAG:
        return ""
    if beleg.p_positionen().exists():
        return "Enthält Preislistenartikel (P) – bitte von Hand weiterführen."
    try:
        beleg.folge_pruefen(Belegart.LIEFERSCHEIN)
    except ValueError as fehler:
        return str(fehler)
    engpaesse = beleg.uebernahme_engpaesse()
    return _engpass_text(engpaesse) if engpaesse else ""


def _offene(mandant) -> list:
    """Noch nicht berechnete Belege aus wiederkehrenden Bestellungen: Bestellungen mit offener Menge und abgeschlossene, noch
    nicht berechnete Lieferscheine."""
    belege = Beleg.objects.filter(mandant=mandant, abo__isnull=False, vorlaeufig=False) \
        .select_related("kunde", "mandant", "abo", "zahlungsbedingung").order_by("belegdatum", "pk")
    auftraege = [b for b in belege.filter(art=Belegart.AUFTRAG, abgeschlossen=False) if b.offene_mengen()]
    lieferscheine = belege.filter(art=Belegart.LIEFERSCHEIN, abgeschlossen=True, rechnungen__isnull=True) \
        .exclude(folgebelege__art=Belegart.RECHNUNG)
    return [*auftraege, *lieferscheine]


def kandidaten(mandant) -> list:
    """Die offenen Belege für die Seite: Zeilen mit „beleg“, „hinweis“ (leer = lieferbar) und „vorkasse“."""
    return [{"beleg": b, "hinweis": _hinderung(b), "vorkasse": bool(b.zahlungsbedingung and b.zahlungsbedingung.vorkasse)}
            for b in _offene(mandant)]


def nicht_gemailt(mandant) -> list:
    """Abgeschlossene Rechnungen aus Abos der letzten Tage, zu denen keine Mail mit der Rechnung erfolgreich rausging."""
    gemailt = MailVersand.objects.filter(beleg=OuterRef("pk"), erfolgreich=True, bezug="")
    return list(Beleg.objects.filter(mandant=mandant, abo__isnull=False, art=Belegart.RECHNUNG, abgeschlossen=True,
                                     abgeschlossen_am__gte=timezone.now() - timedelta(days=NICHT_GEMAILT_TAGE))
                .exclude(Exists(gemailt)).select_related("kunde").order_by("pk"))


@transaction.atomic
def abrechnen(beleg, esd_automatik=True) -> Beleg:
    """Bestellung → Lieferschein → Rechnung (bzw. Lieferschein → Rechnung), beide abgeschlossen. Fehler rollen alles zurück.
    esd_automatik=False: die ESD-Keys zu dieser Rechnung gehen nicht von selbst raus."""
    b = Beleg.objects.select_for_update().get(pk=beleg.pk, mandant=beleg.mandant)
    if b.abo_id is None or b.art not in (Belegart.AUFTRAG, Belegart.LIEFERSCHEIN):
        raise ValueError(f"{b} ist keine offene Abo-Bestellung mehr.")
    if b.art == Belegart.AUFTRAG:
        if b.p_positionen().exists():  # sonst wanderten die P-Positionen ungefragt in ein neues Angebot
            raise ValueError("Enthält Preislistenartikel (P) – bitte von Hand weiterführen.")
        engpaesse = b.uebernahme_engpaesse()
        if engpaesse:  # keine Teillieferung ohne Rückfrage
            raise ValueError(_engpass_text(engpaesse))
        b = b.folgebeleg_erzeugen(art=Belegart.LIEFERSCHEIN)
        b.abschliessen()
    rechnung = b.folgebeleg_erzeugen(art=Belegart.RECHNUNG)
    rechnung.esd_automatik = esd_automatik  # gilt nur für dieses Objekt, siehe esd.versand.nach_abschluss
    rechnung.abschliessen()
    return rechnung


def lauf_beginnen(mandant, ids, mail=False) -> dict:
    """mails zählt alle Mails des Laufs (Rechnungen und ESD-Keys)."""
    return {"offen": [b.pk for b in _offene(mandant) if b.pk in ids], "zeilen": [], "mail": bool(mail), "mails": 0}


def _abrechnen_zeile(beleg, e, stand, benutzer, sichern):
    esd_frei = stand["mails"] < SAMMELVERSAND_MAX
    try:
        rechnung = abrechnen(beleg, esd_automatik=esd_frei)
    except (ValueError, BestandReichtNicht, BelegGesperrt) as fehler:
        e["fehler"] = str(fehler)
        return
    except Exception:
        logger.exception("Abo-Lauf: Beleg %s nicht abgerechnet", beleg.pk)
        e["fehler"] = "Unerwarteter Fehler – bitte diese Bestellung von Hand abrechnen."
        return
    e.update(fehler="", rechnung={"pk": rechnung.pk, "nummer": rechnung.nummer, "brutto": str(rechnung.summe_brutto)})
    esd = getattr(rechnung, "esd_mail", None)
    if esd:
        e["hinweise"].append(esd[1])
        if esd[0] != "warning":  # gesendet oder versucht: zählt beim Mailanbieter
            stand["mails"] += 1
    elif not esd_frei and esd_versand.automatik_faellig(rechnung) and not esd_versand.schon_gesendet(rechnung):
        e["hinweise"].append(f"Höchstens {SAMMELVERSAND_MAX} Mails je Lauf – ESD-Keys von Hand senden.")
    sichern()  # die Rechnung steht: auch nach einem Abbruch beim Senden bleibt das sichtbar
    if not stand["mail"]:
        return
    try:  # ab hier wird nur noch gemeldet
        an, betreff, text = vorschlag(rechnung)
        if not an:
            e["hinweise"].append("Keine E-Mail-Adresse – Rechnung nicht gesendet.")
        elif stand["mails"] >= SAMMELVERSAND_MAX:
            e["hinweise"].append(f"Höchstens {SAMMELVERSAND_MAX} Mails je Lauf – Rechnung bitte später senden.")
        else:
            stand["mails"] += 1
            e["hinweise"].append(f"Rechnung an {beleg_senden(rechnung, an, betreff, text, benutzer=benutzer).an} gesendet.")
    except MailFehler as fehler:
        e["hinweise"].append(str(fehler))
    except Exception:
        logger.exception("Abo-Lauf: Mail zu Beleg %s", rechnung.pk)
        e["hinweise"].append("Rechnung nicht gesendet (unerwarteter Fehler).")


def lauf_fortsetzen(mandant, stand: dict, benutzer=None, sichern=lambda: None, zeitlimit=None) -> dict:
    """Rechnet offene Belege ab, bis das Zeitlimit erreicht ist (mindestens einen). Je Beleg eine Zeile mit „quelle“, „kunde“,
    „rechnung“ (None = übersprungen), „fehler“ und „hinweise“; sichern() läuft vor und nach jedem Beleg."""
    uhr = Zeitlimit(ABSCHNITT if zeitlimit is None else zeitlimit)
    offene = {b.pk: b for b in _offene(mandant)}
    while stand["offen"]:
        beleg = offene.get(stand["offen"].pop(0))
        if beleg is None:  # inzwischen anderswo abgerechnet
            continue
        e = {"quelle": f"{beleg.get_art_display()} {beleg.nummer or ''}".strip(), "kunde": beleg.kunde.name1,
             "rechnung": None, "fehler": UNTERBROCHEN, "hinweise": []}
        stand["zeilen"].append(e)
        sichern()
        _abrechnen_zeile(beleg, e, stand, benutzer, sichern)
        sichern()
        if uhr.abgelaufen():
            break
    return stand
