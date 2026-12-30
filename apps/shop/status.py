"""Zahlungs- und Lieferstatus an die Shop-Bestellung zurückmelden (Wunsch des Nutzers 29.12.2026, Shopware 6).

- Bezahlt: Der Vorgang ist in WaWOK vollständig bezahlt (Zahlung auf Bestellung, Proforma oder Rechnung gebucht).
- Versandt: Die Bestellung ist vollständig berechnet und jede Rechnung wurde gedruckt oder per E-Mail verschickt.
- Sendungsnummern gehen sofort beim Versand an den Shop (tracking.py); was dort scheiterte, wird hier nachgeholt.

Läuft bei jedem Bestellabruf, jeder Status wird je Bestellung einmal gesetzt. Zurückgestellt wird im Shop nichts, und im Shop
stornierte Bestellungen bleiben unberührt. „In Bearbeitung“ und „Abgeschlossen“ setzt services.py."""
import logging
from datetime import datetime, time, timedelta
from decimal import Decimal

from django.db.models import Max, Q, Sum
from django.utils import timezone

from apps.verkauf.models import Beleg, Belegart, Versand

from .models import RechnungAusgabe, ShopBestellung
from .shopware import hauptlieferung, zahlung_der_bestellung

log = logging.getLogger(__name__)

CENT = Decimal("0.01")
NULL = Decimal("0")
MELDE_TAGE = 180  # so lange nach dem Import wird geprüft
ALT_TAGE = 3  # ältere Zahlungen (Nachholen) setzen den Status ohne Mail des Shops an den Kunden
ALT_RECHNUNG_TAGE = 7  # ebenso „Versandt“, wenn eine alte Rechnung noch einmal gedruckt wird
ZAHLBAR = ("open", "in_progress", "unconfirmed", "reminded", "authorized", "paid_partially")
ABGEBROCHEN = ("failed", "cancelled")  # z. B. PayPal abgebrochen, danach überwiesen: erst wieder öffnen


def rechnung_ausgegeben(beleg):
    """Merkt, dass eine Rechnung aus dem Shop gedruckt oder gemailt wurde. Wirft nie: Druck und Mail gehen vor."""
    from .tracking import shopbestellung_zu
    try:
        if beleg.art == Belegart.RECHNUNG and beleg.abgeschlossen and shopbestellung_zu(beleg) is not None:
            RechnungAusgabe.objects.get_or_create(beleg=beleg)
    except Exception:
        log.exception("Ausgabe der Rechnung %s nicht vermerkt", beleg.pk)


def vorgang_belege(auftrag):
    """Alle Belege des Vorgangs für denselben Kunden (eine Kopie für jemand anderen zählt nicht)."""
    from .services import vorgang_ids
    return Beleg.objects.filter(pk__in=vorgang_ids(auftrag), mandant_id=auftrag.mandant_id, kunde_id=auftrag.kunde_id)


def zahlungsstand(auftrag):
    """(Zeitpunkt der letzten Zahlungsbuchung, eingegangener Betrag, vollständig bezahlt?) oder None ohne Geldeingang.
    Vollständig: Der Vorgang ist fertig berechnet und keine Rechnung mehr offen. Vorher (Vorkasse auf Bestellung oder Proforma)
    vergleicht der Aufrufer den Betrag mit der Summe der Shop-Bestellung: Die Summen der Belege in WaWOK taugen dafür nicht,
    sie wandern mit jeder Teilübernahme weiter. Eine nur durch Gutschrift ausgeglichene Rechnung gilt nicht als bezahlt."""
    from apps.finanzen import services as fin
    from apps.finanzen.models import Anzahlungsverrechnung, Zahlung

    from .services import berechnet
    belege = list(vorgang_belege(auftrag).prefetch_related("lieferscheine"))
    ids = [b.pk for b in belege]
    eigene = Zahlung.objects.filter(beleg_id__in=ids).aggregate(s=Sum("betrag"), am=Max("erfasst_am"))
    fremde = Anzahlungsverrechnung.objects.filter(rechnung_id__in=ids).exclude(quelle_id__in=ids).aggregate(
        s=Sum("betrag"), am=Max("erfasst_am"))  # Guthaben aus einem anderen Vorgang
    if (eigene["s"] or NULL) + (fremde["s"] or NULL) <= 0:
        return None
    am = max(z for z in (eigene["am"], fremde["am"]) if z)
    rechnungen = [b for b in belege if b.art == Belegart.RECHNUNG and b.abgeschlossen]
    if berechnet(auftrag):
        return (am, NULL, True) if all(fin.offen(r) <= CENT for r in rechnungen) else None
    # Zahlungen auf eine Sammelrechnung gehören auch zu anderen Bestellungen und zählen hier nicht
    sammel = [b.pk for b in belege if len(b.lieferscheine.all()) > 1]
    betrag = Zahlung.objects.filter(beleg_id__in=set(ids) - set(sammel)).aggregate(s=Sum("betrag"))["s"] or NULL
    return (am, betrag, False) if betrag > 0 else None


def versandt_seit(auftrag):
    """Abschluss der jüngsten Rechnung, wenn alles berechnet ist und jede Rechnung gedruckt oder gemailt wurde, sonst None."""
    from .services import berechnet
    if not berechnet(auftrag):
        return None
    rechnungen = list(vorgang_belege(auftrag).filter(art=Belegart.RECHNUNG, abgeschlossen=True).select_related("shop_ausgabe"))
    if not rechnungen or any(getattr(r, "shop_ausgabe", None) is None for r in rechnungen):
        return None
    return max(r.abgeschlossen_am or timezone.make_aware(datetime.combine(r.belegdatum, time())) for r in rechnungen)


def sendungsnummern(auftrag) -> list:
    return list(Versand.objects.filter(beleg__in=vorgang_belege(auftrag), dienst="dhl").exclude(sendungsnummer="")
                .order_by("pk").values_list("sendungsnummer", flat=True))


def _bezahlt_setzen(client, b, seit) -> bool:
    """Offene Zahlung im Shop auf „Bezahlt“; schon bezahlte oder erstattete bleiben. Rückgabe: geändert?"""
    zahlung = zahlung_der_bestellung(b)
    zustand = ((zahlung or {}).get("stateMachineState") or {}).get("technicalName")
    if zustand not in ZAHLBAR + ABGEBROCHEN:
        return False
    mail = seit >= timezone.now() - timedelta(days=ALT_TAGE)
    if zustand in ABGEBROCHEN:
        client.zahlungsstatus_setzen(zahlung["id"], "reopen", mail=False)
    client.zahlungsstatus_setzen(zahlung["id"], "paid", mail=mail)
    return True


def _nummern_setzen(client, lieferung, nummern):
    """Fehlende Sendungsnummern ergänzen; was im Shop steht, bleibt."""
    codes = list(lieferung.get("trackingCodes") or [])
    neu = list(dict.fromkeys([*codes, *nummern]))
    if neu != codes:
        client.sendungsnummern_setzen(lieferung["id"], neu)


def status_melden(shop, client, ergebnis):
    kandidaten = (ShopBestellung.objects.filter(shop=shop, beleg__isnull=False, im_shop_storniert_am__isnull=True,
                                                importiert_am__gte=timezone.now() - timedelta(days=MELDE_TAGE))
                  .filter(Q(zahlung_gemeldet=False, zahlung_gebucht=False) | Q(versand_gemeldet_am__isnull=True) | Q(tracking_offen=True))
                  .select_related("beleg").order_by("-importiert_am")[:300])
    aufgaben = {}
    for sb in kandidaten:
        geld = None if sb.zahlung_gemeldet or sb.zahlung_gebucht else zahlungsstand(sb.beleg)
        raus = None if sb.versand_gemeldet_am else versandt_seit(sb.beleg)
        if geld or raus or sb.tracking_offen:
            aufgaben[sb.shop_id_extern] = (sb, geld, raus)
        if len(aufgaben) >= 100:
            break
    if not aufgaben:
        return
    fehler = []
    try:
        daten = client.bestellungen(ids=list(aufgaben), limit=100).get("data") or []
    except Exception as f:  # darf den Import nicht scheitern lassen
        daten, fehler = [], [str(f)]
    for b in daten:
        sb, geld, raus = aufgaben[b["id"]]
        if ((b.get("stateMachineState") or {}).get("technicalName")) == "cancelled":
            continue
        zeile = ShopBestellung.objects.filter(pk=sb.pk)
        if geld and (geld[2] or 0 < Decimal(str(b.get("amountTotal") or 0)) <= geld[1] + CENT):
            try:
                if _bezahlt_setzen(client, b, geld[0]):
                    ergebnis["bezahlt"] = ergebnis.get("bezahlt", 0) + 1
                zeile.update(zahlung_gemeldet=True)
            except Exception as f:
                fehler.append(f"{sb.bestellnummer} Bezahlt: {f}")
        if raus or sb.tracking_offen:
            try:
                lieferung = hauptlieferung(b)
                if lieferung is not None:
                    _nummern_setzen(client, lieferung, sendungsnummern(sb.beleg))  # zuerst: die Versandmail des Shops nennt sie
                zeile.update(tracking_offen=False)
                if raus:
                    alt = raus < timezone.now() - timedelta(days=ALT_RECHNUNG_TAGE)
                    zustand = ((lieferung or {}).get("stateMachineState") or {}).get("technicalName")
                    if zustand in ("open", "shipped_partially"):
                        client.lieferstatus_setzen(lieferung["id"], "ship", mail=not alt)
                        ergebnis["versandt"] = ergebnis.get("versandt", 0) + 1
                    # Alte Rechnung nachgedruckt: ihr Datum zählt, damit keine verspätete Bewertungsmail folgt (bewertung.py)
                    zeile.update(versand_gemeldet_am=raus if alt else timezone.now())
            except Exception as f:
                fehler.append(f"{sb.bestellnummer} Versandt: {f}")
    if fehler:
        ergebnis["statusfehler"] = "; ".join(t for t in (ergebnis.get("statusfehler"), *fehler) if t)
