"""Bewertungsmail nach einer erledigten Shop-Bestellung (Wunsch des Nutzers 29.12.2026).

Steht die Bestellung im Shop auf „Abgeschlossen“, „Bezahlt“ und „Versandt“, bittet WaWOK den Kunden einmal höflich um eine Bewertung.
Eingeschaltet ist das je Shop erst mit einem Bewertungslink; der Text steht unter Mailvorlagen (Art „Bitte um Bewertung“).
Maßgebend ist der Stand im Shop zum Zeitpunkt des Versands: Erstattet, zurückgeschickt oder storniert heißt keine Mail. Ebenso keine
Mail bei einer Gutschrift im Vorgang oder einem gesperrten Kunden."""
from datetime import timedelta

from django.db.models import F
from django.utils import timezone

from apps.verkauf.mail import ausfuellen, platzhalter, senden_an
from apps.verkauf.models import Belegart, Mailart

from .models import ShopBestellung
from .shopware import hauptlieferung, zahlung_der_bestellung
from .status import vorgang_belege

BEZUG = "Bewertung"
JE_LAUF = 15  # mehr Mails auf einmal lehnt der Mailanbieter ab
VERSUCHE = 3
NACHFRIST_TAGE = 14  # wird der Link erst später eingetragen, bekommen lange erledigte Bestellungen keine Mail mehr


def _zustand(teil) -> str:
    return ((teil or {}).get("stateMachineState") or {}).get("technicalName") or ""


def erledigt(b: dict) -> bool:
    return (_zustand(b) == "completed" and _zustand(zahlung_der_bestellung(b)) == "paid"
            and _zustand(hauptlieferung(b)) == "shipped")


def _senden(sb, b) -> bool:
    beleg = sb.beleg
    an = (b.get("orderCustomer") or {}).get("email") or beleg.kunde.email
    if not an or beleg.kunde.gesperrt or beleg.kunde.anonymisiert:
        return False
    if vorgang_belege(beleg).filter(art=Belegart.GUTSCHRIFT).exists():
        return False
    # Erst belegen, dann senden: Ein zweiter Lauf zur selben Zeit schickt nichts doppelt
    if not ShopBestellung.objects.filter(pk=sb.pk, bewertung_mail_am__isnull=True).update(
            bewertung_mail_am=timezone.now(), bewertung_versuche=F("bewertung_versuche") + 1):
        return False
    try:
        betreff, text = ausfuellen(beleg.mandant, Mailart.BEWERTUNG, {
            **platzhalter(beleg), "downloads": "", "bestellnummer": sb.bestellnummer, "shop": sb.shop.name,
            "bewertungslink": sb.shop.bewertung_link, "benutzer": beleg.mandant.firmenname})
        senden_an(beleg.mandant, an, betreff, text, beleg=beleg, bezug=BEZUG)
    except Exception:
        ShopBestellung.objects.filter(pk=sb.pk).update(bewertung_mail_am=None)
        raise
    return True


def bewertungen_erbitten(shop, client, ergebnis):
    """Fällige Bewertungsmails senden, höchstens JE_LAUF je Abruf. Fehler stehen im Protokoll, nach VERSUCHE ist Schluss."""
    if not shop.bewertung_link:
        return
    faellig = timezone.now() - timedelta(days=shop.bewertung_tage)
    offen = {sb.shop_id_extern: sb for sb in ShopBestellung.objects.filter(
        shop=shop, beleg__isnull=False, im_shop_storniert_am__isnull=True, bewertung_mail_am__isnull=True,
        bewertung_versuche__lt=VERSUCHE, abschluss_gemeldet=True, versand_gemeldet_am__lte=faellig,
        versand_gemeldet_am__gte=faellig - timedelta(days=NACHFRIST_TAGE))
        .select_related("shop", "beleg__kunde", "beleg__mandant", "beleg__ansprechpartner").order_by("versand_gemeldet_am")[:100]}
    if not offen:
        return
    fehler, gesendet = [], 0
    try:
        daten = client.bestellungen(ids=list(offen), limit=100).get("data") or []
    except Exception as f:  # darf den Import nicht scheitern lassen
        daten, fehler = [], [str(f)]
    for b in daten:
        if gesendet + len(fehler) >= JE_LAUF:
            break
        if not erledigt(b):
            continue
        sb = offen[b["id"]]
        try:
            gesendet += _senden(sb, b)
        except Exception as f:
            fehler.append(f"{sb.bestellnummer} Bewertungsmail: {f}")
    if gesendet:
        ergebnis["bewertungen"] = gesendet
    if fehler:
        ergebnis["statusfehler"] = "; ".join(t for t in (ergebnis.get("statusfehler"), *fehler) if t)
