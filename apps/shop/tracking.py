"""Sendungsnummer an die Shop-Bestellung zurückmelden (Shopware 6: trackingCodes an der order_delivery).

Nur für Belege, die aus einer Shop-Bestellung stammen. Ein Fehler blockiert den Versand in WaWOK nie: er wird im
Shop-Protokoll festgehalten und als Text zurückgegeben."""
from apps.verkauf.models import Beleg, Belegart, Versand

from .models import ShopBestellung, SyncProtokoll
from .shopware import ShopwareClient

WARTEZEIT = 8  # Sekunden; der Versand soll nicht auf einen langsamen Shop warten


def shopbestellung_zu(beleg):
    """Die Shop-Bestellung, aus der der Beleg stammt (über die Vorgänger bis zur Bestellung), sonst None.
    Gleicher Mandant und Kunde: eine Kopie für jemand anderen meldet nichts an die ursprüngliche Bestellung."""
    offen, gesehen = [beleg], set()
    while offen:
        b = offen.pop(0)
        if b.pk in gesehen or len(gesehen) > 20:
            continue
        gesehen.add(b.pk)
        sb = (ShopBestellung.objects.filter(beleg_id=b.pk, shop__mandant_id=beleg.mandant_id, beleg__kunde_id=beleg.kunde_id)
              .select_related("shop").first())
        if sb is not None:
            return sb
        if b.vorgaenger_id:
            offen.append(b.vorgaenger)
        if b.art == Belegart.RECHNUNG:
            offen += list(b.lieferscheine.all())
    return None


def _nummer(versand) -> str:
    # Briefmarke (INTERNETMARKE): die Marken-ID ist keine Sendungsnummer
    return versand.sendungsnummer if versand.dienst == "dhl" else ""


def tracking_melden(versand, client=None, entfernen=False):
    """Rückgabe: None (keine Shop-Bestellung bzw. keine Sendungsnummer), sonst (erfolgreich, Text). Wirft nie.

    Vorhandene Nummern im Shop bleiben stehen, die eigene kommt dazu (entfernen=True: nur die eigene wieder weg,
    z. B. nach dem Storno des Labels). Steht sie schon so da, wird nichts gesendet."""
    nummer = _nummer(versand)
    if not nummer:
        return None
    sb = None
    try:
        sb = shopbestellung_zu(versand.beleg)
        if sb is None or not sb.shop.aktiv:
            return None
        if client is None:
            client = ShopwareClient(sb.shop)
            client.wartezeit = WARTEZEIT
        lieferung_id, codes = client.lieferung_zur_bestellung(sb.shop_id_extern)
        neu = [c for c in codes if c != nummer] if entfernen else list(dict.fromkeys([*codes, nummer]))
        if neu != codes:
            client.sendungsnummern_setzen(lieferung_id, neu)
        text = f"Shop-Bestellung {sb.bestellnummer}: Sendungsnummer {nummer} {'entfernt' if entfernen else 'gemeldet'}"
        ok = True
    except Exception as fehler:  # die Rückmeldung darf den Versand nie scheitern lassen
        bezug = f"Shop-Bestellung {sb.bestellnummer}" if sb else f"Beleg {versand.beleg.nummer}"
        text = f"{bezug}: Sendungsnummer {nummer} nicht {'entfernt' if entfernen else 'gemeldet'}: {fehler}"
        ok = False
    if sb is not None:
        if not ok and not entfernen:
            ShopBestellung.objects.filter(pk=sb.pk).update(tracking_offen=True)  # der nächste Bestellabruf holt es nach (status.py)
        SyncProtokoll.objects.create(shop=sb.shop, art="versand", erfolgreich=ok, meldung=text[:500])
    return ok, text


def shop_ids(versendungen) -> set:
    """IDs der Versendungen, die zu einer Shop-Bestellung gehören (für die Anzeige in der Versandliste). Dieselbe Regel wie
    shopbestellung_zu, aber für alle gemeinsam geladen: je Vorgängerstufe eine Abfrage statt mehrerer je Sendung."""
    versendungen = [v for v in versendungen if v.dienst == Versand.DIENSTE[0][0]]
    vorher, offen = {}, {v.beleg_id for v in versendungen}
    for _ in range(20):
        if not offen:
            break
        neu = {pk: set() for pk in offen}
        for pk, art, vorgaenger, lieferschein in Beleg.objects.filter(pk__in=offen) \
                .values_list("pk", "art", "vorgaenger_id", "lieferscheine__pk"):
            neu[pk].update(i for i in (vorgaenger, lieferschein if art == Belegart.RECHNUNG else None) if i)
        vorher.update(neu)
        offen = {i for eltern in neu.values() for i in eltern} - set(vorher)
    bestellungen = set(ShopBestellung.objects.filter(beleg_id__in=list(vorher))
                       .values_list("beleg_id", "shop__mandant_id", "beleg__kunde_id"))
    ergebnis = set()
    for v in versendungen:
        offen, gesehen = [v.beleg_id], set()
        while offen:
            pk = offen.pop()
            if pk in gesehen:
                continue
            gesehen.add(pk)
            if (pk, v.beleg.mandant_id, v.beleg.kunde_id) in bestellungen:
                ergebnis.add(v.pk)
                break
            offen += vorher.get(pk, ())
    return ergebnis
