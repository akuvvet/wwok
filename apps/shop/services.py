import hashlib
import json
import os
import re
import time
import uuid
from datetime import datetime, timedelta, timezone as tz
from decimal import ROUND_HALF_UP, Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.html import escape, linebreaks

from apps.finanzen.models import Zahlart
from apps.finanzen.services import zahlung_buchen
from apps.lager.models import bestand, gruppen_verfuegbar, reserviert
from apps.stammdaten.models import Anschriftart, Ansprechpartner, Artikel, Kategorie, Kunde, Kundenanschrift, Stammnummer, Zahlungsbedingung
from apps.stammdaten.preise import stufenpreis
from apps.verkauf.models import Beleg, Belegart, Position

from .models import ShopArtikel, ShopBestellung, ShopKategorie, ShopVariante, SyncProtokoll
from . import merkmale, varianten
from .shopware import BILDTYPEN, STANDARD_WAEHRUNG_EUR, ShopFehler, ShopwareClient

CENT = Decimal("0.01")
MAX_DEAKTIVIEREN = 50  # mehr auf einmal nur nach ausdrücklichem Auslösen
ZEITLIMIT_TAKT = 480  # Sekunden; der Zeitplan startet alle 10 Minuten


def g(daten, *pfad, standard=""):
    """Verschachtelte Werte defensiv lesen (Shopware liefert fehlende Teile als None)."""
    for schluessel in pfad:
        if isinstance(daten, list):
            daten = daten[schluessel] if isinstance(schluessel, int) and len(daten) > schluessel else None
        elif isinstance(daten, dict):
            daten = daten.get(schluessel)
        else:
            return standard
        if daten is None:
            return standard
    return daten


def dez(wert) -> Decimal:
    return Decimal(str(wert or 0))


def netto(brutto, steuersatz) -> Decimal:
    return (dez(brutto) / (1 + dez(steuersatz) / 100)).quantize(CENT, rounding=ROUND_HALF_UP)


def shop_netto(wert, steuersatz, steuerstatus: str) -> Decimal:
    """Netto eines Shop-Betrags: Bestellungen von Netto-Kunden tragen ihre Preise bereits ohne Steuer."""
    if steuerstatus in ("net", "tax-free"):
        return dez(wert).quantize(CENT, rounding=ROUND_HALF_UP)
    return netto(wert, steuersatz)


# ---- Bestellimport -----------------------------------------------------------------------------------

def adresse_text(a: dict) -> str:
    name = " ".join(t for t in (g(a, "firstName"), g(a, "lastName")) if t)
    firma = g(a, "company")
    zeilen = [firma or name, name if firma else "", g(a, "street"), f"{g(a, 'zipcode')} {g(a, 'city')}".strip()]
    land = g(a, "country", "iso")
    if land and land != "DE":
        zeilen.append(land)
    return "\n".join(z for z in zeilen if z)


def kunde_finden_oder_anlegen(shop, bestellung: dict, rechnung: dict, versand: dict):
    email = (g(bestellung, "orderCustomer", "email") or "").strip()
    kunde = None
    if email:
        kunde = Kunde.objects.filter(email__iexact=email).first()
        if kunde is None:
            ap = Ansprechpartner.objects.filter(email__iexact=email, kunde__isnull=False).select_related("kunde").first()
            kunde = ap.kunde if ap else None
    if kunde:
        return kunde, False
    firma = g(rechnung, "company") or g(bestellung, "orderCustomer", "company")
    vorname = g(bestellung, "orderCustomer", "firstName") or g(rechnung, "firstName")
    nachname = g(bestellung, "orderCustomer", "lastName") or g(rechnung, "lastName")
    person = f"{vorname} {nachname}".strip()
    kunde = Kunde.objects.create(
        nummer=Stammnummer.naechste(Stammnummer.Art.KUNDE), name1=(firma or person)[:150], name2=(person if firma else "")[:150],
        strasse=g(rechnung, "street")[:200], plz=g(rechnung, "zipcode")[:10], ort=g(rechnung, "city")[:100],
        land=(g(rechnung, "country", "iso") or "DE")[:2], email=email[:254], telefon=(g(rechnung, "phoneNumber") or "")[:50],
        kundenart="gewerblich" if firma else "endkunde", gesellschaftsform="" if firma else "privat",
        zahlungsbedingung=shop.standard_zahlungsbedingung)
    Ansprechpartner.objects.create(kunde=kunde, nachname=(nachname or person or "Kunde")[:100], vorname=vorname[:100],
                                   email=email[:254], hauptkontakt=True)
    if versand and adresse_text(versand) != adresse_text(rechnung):
        Kundenanschrift.objects.create(
            kunde=kunde, art=Anschriftart.VERSAND, standard=True, name1=(g(versand, "company") or f"{g(versand, 'firstName')} {g(versand, 'lastName')}").strip()[:150],
            strasse=g(versand, "street")[:200], plz=g(versand, "zipcode")[:10], ort=g(versand, "city")[:100],
            land=(g(versand, "country", "iso") or "DE")[:2])
    return kunde, True


def zahlart_von(name: str) -> str:
    n = name.lower()
    if "paypal" in n:
        return Zahlart.PAYPAL
    if "kredit" in n or "card" in n or "visa" in n or "master" in n:
        return Zahlart.KARTE
    if "lastschrift" in n or "sepa" in n:
        return Zahlart.LASTSCHRIFT
    return Zahlart.UEBERWEISUNG


@transaction.atomic
def bestellung_importieren(shop, b: dict):
    """Eine Shopware-Bestellung als Beleg Bestellung anlegen; Rückgabe: ShopBestellung."""
    extern_id, nummer = b["id"], str(b.get("orderNumber", ""))
    bekannt = ShopBestellung.objects.filter(shop=shop, shop_id_extern=extern_id).first()
    if bekannt is not None:
        status_nachziehen(bekannt, b)
        return None
    adressen = {a["id"]: a for a in (b.get("addresses") or [])}
    rechnung = adressen.get(b.get("billingAddressId")) or next(iter(adressen.values()), {})
    lieferung = (b.get("deliveries") or [{}])[0] or {}
    versand = g(lieferung, "shippingOrderAddress", standard={}) or adressen.get(g(lieferung, "shippingOrderAddressId", standard=None)) or rechnung
    kunde, neu = kunde_finden_oder_anlegen(shop, b, rechnung, versand)

    zahlart_name = g((b.get("transactions") or [{}])[0], "paymentMethod", "name")
    zb_nummer = shop.zahlungszuordnung.get(zahlart_name) if zahlart_name else None
    zb = Zahlungsbedingung.objects.filter(nummer=zb_nummer).first() if zb_nummer else None
    beleg = Beleg.objects.create(
        mandant=shop.mandant, art=Belegart.AUFTRAG, kunde=kunde,
        ansprechpartner=kunde.ansprechpartner.filter(hauptkontakt=True).first(),
        belegdatum=datetime.fromisoformat((b.get("orderDateTime") or b.get("createdAt")).replace("Z", "+00:00")).date(),
        zahlungsbedingung=zb or shop.standard_zahlungsbedingung or kunde.zahlungsbedingung,
        rechnungsanschrift=adresse_text(rechnung), versandanschrift=adresse_text(versand),
        versandart=g(lieferung, "shippingMethod", "name")[:100], referenz=nummer[:100],
        bemerkung=f"Shop: {shop.name}, Bestellung {nummer}" + (f"\nKundenkommentar: {b['customerComment']}" if b.get("customerComment") else ""))
    hinweise = []
    if neu:
        hinweise.append(f"Neukunde {kunde.nummer} angelegt")
    steuerstatus = b.get("taxStatus") or g(b, "price", "taxStatus") or "gross"
    ohne_steuer = steuerstatus == "tax-free"
    for z in b.get("lineItems") or []:
        steuer = Decimal("0") if ohne_steuer else dez(g(z, "price", "calculatedTaxes", 0, "taxRate", standard=19))
        if z.get("type") not in (None, "product"):
            # Gutschein, Rabatt, Zuschlag: als Textzeile mit ihrem (meist negativen) Betrag – der Shop hat ihn im Zahlbetrag
            # schon abgezogen, ohne die Zeile bliebe die Rechnung um diesen Betrag offen. Zeilen ohne Betrag entfallen.
            if dez(z.get("unitPrice")):
                Position.objects.create(
                    beleg=beleg, typ="L", bezeichnung=str(z.get("label") or "Gutschein/Rabatt aus dem Shop")[:255],
                    menge=dez(z.get("quantity") or 1), einzelpreis=shop_netto(z.get("unitPrice"), steuer, steuerstatus),
                    steuer_prozent=steuer)
            continue
        produktnummer = g(z, "payload", "productNumber")
        artikel = Artikel.objects.filter(nummer=produktnummer).first() if produktnummer else None
        katalog, variante = None, None
        if artikel is None and produktnummer:  # Variante eines PC-Systems (wählbares Gehäuse)
            variante = ShopVariante.objects.filter(shop=shop, nummer=produktnummer).select_related("artikel", "gehaeuse").first()
            if variante is not None:
                artikel = variante.artikel
        if artikel is None:
            from .katalog import katalogartikel_fuer  # Katalogartikel: Preislistenartikel ohne eigenen Artikel
            katalog = katalogartikel_fuer(shop, produktnummer)
            if katalog is not None and katalog.artikel_id:  # inzwischen eingegangen: eigener Artikel
                artikel, katalog = katalog.artikel, None
        if katalog is not None:
            hinweise.append(f"Katalogartikel {produktnummer}: bei {katalog.lieferant.kurz} bestellen")
            Position.objects.create(
                beleg=beleg, typ="P", preisliste_artikel=katalog, bezeichnung=str(z.get("label") or katalog.bezeichnung)[:255],
                menge=dez(z.get("quantity") or 1), einzelpreis=shop_netto(z.get("unitPrice"), steuer, steuerstatus), steuer_prozent=steuer)
            continue
        if artikel is None:
            hinweise.append(f"Artikel {produktnummer or z.get('label')} nicht im ERP")
        gruppe = artikel is not None and artikel.typ == "G"  # Gruppenartikel: Preis steht am Kopf, die Komponenten buchen das Lager ab
        kopf = Position.objects.create(
            beleg=beleg, typ=artikel.typ if artikel else "L", artikel=artikel, bezeichnung=str(z.get("label") or produktnummer)[:255],
            menge=dez(z.get("quantity") or 1), einzelpreis=shop_netto(z.get("unitPrice"), steuer, steuerstatus), steuer_prozent=steuer,
            zusatztext=(f"Gehäuse: {variante.name}" if variante and variante.gehaeuse_id else "") if artikel
            else f"Artikelnummer im Shop: {produktnummer}", preis_fest=gruppe)
        if gruppe:
            from apps.stammdaten.systeme import gehaeuse_tausch
            from apps.verkauf.gruppen import unterpositionen_anlegen
            tausch = gehaeuse_tausch(artikel, variante.gehaeuse) if variante and variante.gehaeuse_id else {}
            if variante and variante.gehaeuse_id:
                hinweise.append(f"Komplettsystem {artikel.nummer} mit Gehäuse {variante.gehaeuse.nummer}"
                                + ("" if tausch else " – Gehäuse nicht getauscht, bitte prüfen"))
            unterpositionen_anlegen(kopf, artikel, kunde, mit_preis=False, steuer=steuer, tausch=tausch)
            if artikel.komponenten.filter(preislistenartikel__isnull=False).exists():
                hinweise.append(f"Komplettsystem {artikel.nummer}: Komponenten bei den Lieferanten bestellen")
    versandkosten = g(lieferung, "shippingCosts", "totalPrice", standard=g(b, "shippingCosts", "totalPrice", standard=0))
    if dez(versandkosten):
        beleg.versandkosten = shop_netto(versandkosten, g(lieferung, "shippingCosts", "calculatedTaxes", 0, "taxRate", standard=19), steuerstatus)
        beleg.save()
    if not beleg.positionen.filter(einzelpreis__gte=0).exists():
        raise ValueError(f"Bestellung {nummer} enthält keine Produktpositionen.")
    beleg.berechne()
    if abs(beleg.summe_brutto - dez(b.get("amountTotal"))) > Decimal("0.05"):
        hinweise.append(f"Summe ERP {beleg.summe_brutto} € weicht vom Shop ({dez(b.get('amountTotal'))} €) ab")
    status = g((b.get("transactions") or [{}])[0], "stateMachineState", "technicalName")
    gebucht = False
    if status == "paid":  # bereits bezahlt (z. B. PayPal) → Anzahlung auf die Bestellung
        zahlung_buchen(beleg, dez(b.get("amountTotal")), beleg.belegdatum, zahlart_von(zahlart_name or ""),
                       f"Shop {nummer}: {zahlart_name}"[:200])
        gebucht = True
    sb = ShopBestellung.objects.create(shop=shop, shop_id_extern=extern_id, bestellnummer=nummer, beleg=beleg,
                                       hinweis="; ".join(hinweise)[:300], zahlung_gebucht=gebucht)
    if g(b, "stateMachineState", "technicalName") == "cancelled":
        status_nachziehen(sb, b)
    return sb


def schon_bezahlt(beleg) -> bool:
    """Steht auf der Bestellung oder einem ihrer Folgebelege (Lieferschein, Rechnung) schon eine aktive Zahlung? Dann wurde der
    Geldeingang bereits gebucht (von Hand oder über den Bankabgleich) und darf nicht ein zweites Mal gebucht werden."""
    from apps.finanzen.models import Zahlung
    ids, neu = {beleg.pk}, {beleg.pk}
    while neu:
        neu = set(Beleg.objects.filter(vorgaenger_id__in=neu).values_list("pk", flat=True)) - ids
        ids |= neu
    return Zahlung.objects.filter(beleg_id__in=ids, storno_zu__isnull=True, storniert_durch__isnull=True).exists()


def status_nachziehen(sb, b: dict):
    """Zahl- und Stornostatus einer schon importierten Bestellung nachziehen. Bezahlt: die Zahlung wird genau einmal auf die
    Bestellung gebucht. Im Shop storniert: WaWOK storniert nichts, es wird nur ein Hinweis gespeichert (Entscheidung Nutzer)."""
    with transaction.atomic():
        sb = ShopBestellung.objects.select_for_update().select_related("beleg").get(pk=sb.pk)  # Sperre gegen doppelte Zahlungsbuchung
        felder = []
        if not sb.im_shop_storniert_am and g(b, "stateMachineState", "technicalName") == "cancelled":
            sb.im_shop_storniert_am = timezone.now()
            felder.append("im_shop_storniert_am")
        transaktion = (b.get("transactions") or [{}])[0] or {}
        if not sb.zahlung_gebucht and not sb.zahlung_gemeldet and g(transaktion, "stateMachineState", "technicalName") == "paid" and sb.beleg_id:
            zahlart_name = g(transaktion, "paymentMethod", "name")
            try:
                if schon_bezahlt(sb.beleg):
                    raise ValueError("im Vorgang ist schon eine Zahlung gebucht – bitte prüfen")
                with transaction.atomic():
                    zahlung_buchen(sb.beleg, dez(b.get("amountTotal")), timezone.localdate(), zahlart_von(zahlart_name or ""),
                                   f"Shop {sb.bestellnummer}: {zahlart_name}"[:200])
                sb.zahlung_gebucht = True
                felder.append("zahlung_gebucht")
            except ValueError as fehler:  # z. B. Beleg nicht mehr zahlbar: nicht raten, Hinweis für die Prüfung
                text = f"Im Shop bezahlt, Zahlung nicht gebucht: {fehler}"
                if text[:100] not in sb.hinweis:
                    sb.hinweis = "; ".join(t for t in (sb.hinweis, text) if t)[:300]
                    felder.append("hinweis")
        if felder:
            sb.save(update_fields=felder)
    return sb


def _in_bearbeitung_melden(shop, client, ergebnis):
    """Importierte Bestellungen im Shop von „Offen“ auf „In Bearbeitung“ setzen (Wunsch des Nutzers 11.12.2026), damit im Shop
    sichtbar ist, dass WaWOK sie übernommen hat. Jede Bestellung einmal; schlägt der Aufruf fehl, folgt der nächste Versuch beim
    nächsten Abruf. Steht sie im Shop schon anders (in Bearbeitung, abgeschlossen, storniert), bleibt sie unverändert."""
    ids = list(ShopBestellung.objects.filter(
        shop=shop, status_gemeldet=False, importiert_am__gte=timezone.now() - timedelta(days=NACHZIEHEN_TAGE))
        .values_list("shop_id_extern", flat=True)[:100])
    if not ids:
        return
    try:
        daten = client.bestellungen(ids=ids).get("data") or []
    except Exception as fehler:  # darf den Import nicht scheitern lassen
        ergebnis["statusfehler"] = str(fehler)
        return
    fehler = []
    for b in daten:
        try:
            if g(b, "stateMachineState", "technicalName") == "open":
                client.bestellstatus_setzen(b["id"], "process")
                ergebnis["in_bearbeitung"] = ergebnis.get("in_bearbeitung", 0) + 1
            ShopBestellung.objects.filter(shop=shop, shop_id_extern=b["id"]).update(status_gemeldet=True)
        except Exception as f:
            fehler.append(f"{b.get('orderNumber', '?')}: {f}")
    if fehler:
        ergebnis["statusfehler"] = "; ".join(t for t in (ergebnis.get("statusfehler"), "In Bearbeitung setzen: " + "; ".join(fehler)) if t)


def vorgang_ids(auftrag) -> set:
    """IDs der Bestellung und aller Folgebelege, auch über Lieferschein und Sammelrechnung."""
    ids, neu = {auftrag.pk}, {auftrag.pk}
    while neu:
        neu = (set(Beleg.objects.filter(vorgaenger_id__in=neu).values_list("pk", flat=True))
               | set(Beleg.objects.filter(lieferscheine__in=neu).values_list("pk", flat=True))) - ids
        ids |= neu
    return ids


def berechnet(auftrag) -> bool:
    """Ist die Shop-Bestellung in WaWOK vollständig berechnet? Nichts mehr offen, im Vorgang (auch über Lieferschein oder
    Sammelrechnung) steht eine abgeschlossene Rechnung, und nichts steckt noch in einem Rechnungsentwurf, einem nicht
    abgerechneten Lieferschein oder einer wartenden Proforma."""
    # Eine in die Rechnung umgewandelte Bestellung ist derselbe Beleg: nichts mehr zu übernehmen
    if auftrag is None or (auftrag.art == Belegart.AUFTRAG and auftrag.offene_mengen()):
        return False
    from apps.finanzen.anzahlung import wartet
    belege = list(Beleg.objects.filter(pk__in=vorgang_ids(auftrag), mandant_id=auftrag.mandant_id, kunde_id=auftrag.kunde_id))
    rechnungen = {b.pk for b in belege if b.art == Belegart.RECHNUNG and b.abgeschlossen}
    if not rechnungen:
        return False
    for b in belege:
        if b.pk in rechnungen or b.art not in (Belegart.RECHNUNG, Belegart.LIEFERSCHEIN, Belegart.PROFORMA) or not b.positionen.exists():
            continue
        if b.art == Belegart.RECHNUNG or (b.art == Belegart.PROFORMA and wartet(b)):
            return False
        if b.art == Belegart.LIEFERSCHEIN and b.vorgaenger_id not in rechnungen and not (
                Beleg.objects.filter(art=Belegart.RECHNUNG, abgeschlossen=True).filter(Q(vorgaenger=b) | Q(lieferscheine=b)).exists()):
            return False
    return True


ABSCHLUSS_TAGE = 180  # so lange nach dem Import wird geprüft, ob die Bestellung in WaWOK berechnet wurde


def _abschluss_melden(shop, client, ergebnis):
    """Bestellungen, die in WaWOK zur Rechnung geworden sind, im Shop auf „Abgeschlossen“ setzen (Wunsch des Nutzers 11.12.2026).
    Shopware erlaubt „Abgeschlossen“ nur aus „In Bearbeitung“: eine noch offene Bestellung wird erst in Bearbeitung gesetzt.
    Schon abgeschlossene oder stornierte bleiben unverändert. Bei einem Fehler folgt der nächste Versuch beim nächsten Abruf."""
    kandidaten = [sb for sb in ShopBestellung.objects.filter(shop=shop, abschluss_gemeldet=False, im_shop_storniert_am__isnull=True,
                                                             beleg__isnull=False, importiert_am__gte=timezone.now() - timedelta(days=ABSCHLUSS_TAGE))
                  .select_related("beleg").order_by("-importiert_am")[:300]
                  if berechnet(sb.beleg)][:100]
    if not kandidaten:
        return
    try:
        daten = client.bestellungen(ids=[sb.shop_id_extern for sb in kandidaten]).get("data") or []
    except Exception as fehler:
        ergebnis["statusfehler"] = str(fehler)
        return
    fehler = []
    for b in daten:
        try:
            zustand = g(b, "stateMachineState", "technicalName")
            if zustand == "open":
                client.bestellstatus_setzen(b["id"], "process")
                zustand = "in_progress"
            if zustand == "in_progress":
                client.bestellstatus_setzen(b["id"], "complete")
                ergebnis["abgeschlossen"] = ergebnis.get("abgeschlossen", 0) + 1
            ShopBestellung.objects.filter(shop=shop, shop_id_extern=b["id"]).update(abschluss_gemeldet=True, status_gemeldet=True)
        except Exception as f:
            fehler.append(f"{b.get('orderNumber', '?')}: {f}")
    if fehler:
        ergebnis["statusfehler"] = "; ".join(t for t in (ergebnis.get("statusfehler"), "Abschließen: " + "; ".join(fehler)) if t)


NACHZIEHEN_TAGE = 60  # so lange wird der Status noch nicht bezahlter, nicht stornierter Shop-Bestellungen nachgefragt


def _offene_nachziehen(shop, client, ergebnis):
    """Bestellungen, die älter als der Abrufzeitraum sind, können sich im Shop noch ändern (bezahlt, storniert)."""
    offen = list(ShopBestellung.objects.filter(
        shop=shop, importiert_am__gte=timezone.now() - timedelta(days=NACHZIEHEN_TAGE), im_shop_storniert_am__isnull=True,
        zahlung_gebucht=False).values_list("shop_id_extern", flat=True)[:100])
    if not offen:
        return
    try:
        for b in client.bestellungen(ids=offen).get("data") or []:
            sb = ShopBestellung.objects.filter(shop=shop, shop_id_extern=b.get("id")).first()
            if sb is not None:
                status_nachziehen(sb, b)
    except Exception as fehler:  # Statusabfrage darf den Import neuer Bestellungen nicht scheitern lassen
        ergebnis["statusfehler"] = str(fehler)


def bestellungen_abrufen(shop, client=None) -> dict:
    """Holt neue Bestellungen seit dem letzten Import (mit einem Tag Überlappung, Dubletten werden erkannt)."""
    client = client or ShopwareClient(shop)
    seit = (shop.letzter_bestellimport - timedelta(days=1)) if shop.letzter_bestellimport else None
    start = timezone.now()
    ergebnis = {"neu": 0, "bekannt": 0, "fehler": []}
    seite = 1
    while True:
        antwort = client.bestellungen(seit, seite)
        daten = antwort.get("data") or []
        for b in daten:
            try:
                if bestellung_importieren(shop, b) is None:
                    ergebnis["bekannt"] += 1
                else:
                    ergebnis["neu"] += 1
            except Exception as fehler:  # eine fehlerhafte Bestellung darf den ganzen Abruf nicht abbrechen
                ergebnis["fehler"].append(f"{b.get('orderNumber', '?')}: {fehler}")
        if len(daten) < 50:
            break
        seite += 1
    _offene_nachziehen(shop, client, ergebnis)
    _in_bearbeitung_melden(shop, client, ergebnis)
    from .status import status_melden
    status_melden(shop, client, ergebnis)  # Zahlung und Lieferung
    _abschluss_melden(shop, client, ergebnis)
    from .bewertung import bewertungen_erbitten
    bewertungen_erbitten(shop, client, ergebnis)
    if not ergebnis["fehler"]:  # bei Fehlern bleibt der Zeitpunkt stehen, damit die Bestellung erneut versucht wird
        shop.letzter_bestellimport = start
        shop.save(update_fields=["letzter_bestellimport"])
    SyncProtokoll.objects.create(
        shop=shop, art="bestellungen", erfolgreich=not ergebnis["fehler"],
        meldung=(f"{ergebnis['neu']} neu, {ergebnis['bekannt']} bereits bekannt"
        + (f", im Shop auf „In Bearbeitung“ gesetzt: {ergebnis['in_bearbeitung']}" if ergebnis.get("in_bearbeitung") else "")
        + (f", im Shop auf „Bezahlt“ gesetzt: {ergebnis['bezahlt']}" if ergebnis.get("bezahlt") else "")
        + (f", im Shop auf „Versandt“ gesetzt: {ergebnis['versandt']}" if ergebnis.get("versandt") else "")
        + (f", im Shop auf „Abgeschlossen“ gesetzt: {ergebnis['abgeschlossen']}" if ergebnis.get("abgeschlossen") else "")
        + (f", Bewertungsmails: {ergebnis['bewertungen']}" if ergebnis.get("bewertungen") else "")
        + (f", Statusabfrage fehlgeschlagen: {ergebnis['statusfehler']}"[:150] if ergebnis.get("statusfehler") else "") + (f", Fehler: {'; '.join(ergebnis['fehler'])}"[:350] if ergebnis["fehler"] else ""))[:500])
    return ergebnis


# ---- Bestand und Preise ------------------------------------------------------------------------------

def meldebestand(shop, artikel):
    """Nur der verfügbare Bestand (Bestand − Reservierungen − Sicherheitsbestand) wird gemeldet."""
    if artikel.typ == "G":
        from apps.stammdaten.systeme import lieferbar
        frei = gruppen_verfuegbar(shop.mandant, artikel)
        beim_lieferanten = lieferbar(artikel)  # Komplettsystem: Bestand der Lieferanten für die P-Komponenten
        if beim_lieferanten is not None:
            frei = beim_lieferanten if frei is None else min(frei, beim_lieferanten)
        return None if frei is None else max(int(frei) - shop.bestand_puffer, 0)
    if artikel.typ == "A":
        frei = bestand(shop.mandant, artikel) - reserviert(shop.mandant, artikel)
        return max(int(frei) - shop.bestand_puffer, 0)
    return None


def verkaufspreis(shop, artikel, stufe=None):
    """Netto und brutto der Preisstufe (ohne Angabe die des Shops) je Stück; ohne Preis (None, None).
    Der VK im Artikel gilt je Preiseinheit (z. B. je 100 Stück); der Shop verkauft Stück, deshalb wird geteilt."""
    netto_preis = stufenpreis(artikel, stufe or shop.preisstufe)
    if netto_preis is None:
        return None, None
    einheit = Decimal(getattr(artikel, "preiseinheit", 1) or 1)
    if einheit != 1:
        netto_preis = (netto_preis / einheit).quantize(CENT, rounding=ROUND_HALF_UP)
    return netto_preis, (netto_preis * (1 + artikel.steuersatz.prozent / 100)).quantize(CENT, rounding=ROUND_HALF_UP)


def preisliste(netto_preis, brutto) -> list:
    return [{"currencyId": STANDARD_WAEHRUNG_EUR, "gross": float(brutto), "net": float(netto_preis), "linked": True}]


def produktpreis(artikel, preis_netto, preis_brutto) -> list:
    """Standardpreis des Produkts; mit UVP des Artikels (netto) als Listenpreis, den Shopware durchgestrichen zeigt."""
    eintrag = preisliste(preis_netto, preis_brutto)
    if artikel.uvp:
        uvp = (artikel.uvp / Decimal(getattr(artikel, "preiseinheit", 1) or 1)).quantize(CENT, rounding=ROUND_HALF_UP)  # je Stück wie der Preis
        brutto = (uvp * (1 + artikel.steuersatz.prozent / 100)).quantize(CENT, rounding=ROUND_HALF_UP)
        eintrag[0]["listPrice"] = {"currencyId": STANDARD_WAEHRUNG_EUR, "gross": float(brutto), "net": float(uvp), "linked": True}
    return eintrag


def grundpreis_felder(artikel, einheiten) -> dict:
    """Shopware-Felder für den Grundpreis: Inhalt (purchaseUnit = 1 / Faktor), Bezugsgröße 1 und Einheit.
    Leer, wenn der Artikel keinen Grundpreis hat oder die Einheit im Shop fehlt (dann bleibt der Grundpreis dort unberührt)."""
    if not artikel.grundpreis_faktor or not artikel.grundpreis_einheit.strip():
        return {}
    name = artikel.grundpreis_einheit.strip().casefold()
    treffer = [e["id"] for e in einheiten if name in ((e.get("shortCode") or "").strip().casefold(), (e.get("name") or "").strip().casefold())]
    if not treffer:
        return {}
    inhalt = (Decimal(1) / artikel.grundpreis_faktor).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    return {"purchaseUnit": float(inhalt), "referenceUnit": 1.0, "unitId": treffer[0]}


def kundenpreis(shop, artikel) -> tuple:
    """Eigener Preis für angemeldete Kunden als Shopware-Staffelpreis mit Regel; (Eintrag, Brutto) oder (None, None)."""
    if not shop.preisstufe_kunden or not shop.regel_kunden_id:
        return None, None
    preis_netto, preis_brutto = verkaufspreis(shop, artikel, shop.preisstufe_kunden)
    if not preis_brutto:
        return None, None
    return {"id": feste_id(shop, "kundenpreis", artikel.pk), "ruleId": shop.regel_kunden_id, "quantityStart": 1, "quantityEnd": None,
            "price": preisliste(preis_netto, preis_brutto)}, preis_brutto


def regel_pruefen(shop, client) -> bool:
    """Eine falsche Regel-ID würde jeden Schreibvorgang samt Bestand scheitern lassen, deshalb vorher prüfen."""
    if not shop.preisstufe_kunden or not shop.regel_kunden_id:
        return True
    if client.regel_vorhanden(shop.regel_kunden_id):
        return True
    SyncProtokoll.objects.create(shop=shop, art="abgleich", erfolgreich=False, meldung=(
        f"Die Regel {shop.regel_kunden_id} gibt es im Shop nicht. Kundenpreise wurden nicht gesendet, Bestand und Standardpreis schon."))
    return False


def nicht_mehr_online(shop, client, alle=False, nummer="") -> list:
    """Zuvor gemeldete Artikel, die offline sind, im Shop deaktivieren. Gelöscht wird nichts; Artikel, die WaWOK nie
    gemeldet hat, bleiben unberührt, auch wenn sie im Shop stehen. Mit 'nummer' nur dieser Artikel, und zwar auch dann
    erneut, wenn er schon als deaktiviert gilt (im Shop kann er von Hand wieder eingeschaltet worden sein)."""
    sichtbar = Artikel.objects.shop_sichtbar().filter(typ__in=["A", "G"]).values("pk")
    zuordnungen = ShopArtikel.objects.filter(shop=shop).exclude(artikel__in=sichtbar).select_related("artikel")
    zuordnungen = list(zuordnungen.filter(artikel__nummer=nummer) if nummer else zuordnungen.filter(im_shop_aktiv=True))
    if not zuordnungen:
        return []
    # Bewusst über Offline-Kategorien abgeschaltet (alle Kategorien des Artikels offline): kein Importfehler, die Schutzgrenze gilt dafür nicht
    wegen_ids = set(Artikel.objects.wegen_kategorie_offline().filter(pk__in=[z.artikel_id for z in zuordnungen]).values_list("pk", flat=True))
    # ebenso von WaWOK selbst abgeschaltet, weil kein Lieferant den Artikel mehr führt (Entscheidung des Nutzers 06.12.2026)
    wegen_ids |= {z.artikel_id for z in zuordnungen if z.artikel.ohne_lieferant_offline_am}
    wegen_kategorie = [z for z in zuordnungen if z.artikel_id in wegen_ids]
    sonstige = [z for z in zuordnungen if z not in wegen_kategorie]
    if len(sonstige) > MAX_DEAKTIVIEREN and not alle:  # z. B. Importfehler: nicht den ganzen Shop abschalten
        SyncProtokoll.objects.create(shop=shop, art="abgleich", erfolgreich=False, meldung=(
            f"{len(sonstige)} Artikel wären im Shop zu deaktivieren, das ist ungewöhnlich viel. Nichts deaktiviert. "
            "Stimmt es, „Bestand & Preise senden“ mit „alle Artikel“ auslösen."))
        zuordnungen = wegen_kategorie
        if not zuordnungen:
            return []
    vorhanden = [z.produkt_id for z in zuordnungen if client.produkt_vorhanden(z.produkt_id)]  # nie über die Nummer: sie kann inzwischen einem fremden Produkt gehören
    if vorhanden:
        client.produkte_aktualisieren([{"id": produkt_id, "active": False} for produkt_id in vorhanden])
    for z in zuordnungen:  # im Shop gelöschte Produkte sind ebenso erledigt
        z.im_shop_aktiv = False
        z.save(update_fields=["im_shop_aktiv"])
    return vorhanden


def verwaiste_entfernen(shop, vorhandene_ids) -> list:
    """Zuordnungen entfernen, deren Kategorie im Shop gelöscht wurde (Entscheidung des Nutzers 10.12.2026). Danach entscheidet der
    Online-Haken in WaWOK: Online-Kategorien mit Online-Artikeln ordnet bzw. legt der nächste Artikeldaten-Lauf über den Pfad neu an;
    soll eine Kategorie im Shop wegbleiben, wird sie in WaWOK offline gestellt. Gibt die Namen der entfernten Kategorien zurück."""
    vorhandene_ids = set(vorhandene_ids)
    if not vorhandene_ids:  # leere Antwort des Shops (z. B. Fehler): nichts entfernen
        return []
    weg = [z for z in ShopKategorie.objects.filter(shop=shop).select_related("kategorie") if z.kategorie_id_extern not in vorhandene_ids]
    if not weg:
        return []
    ShopKategorie.objects.filter(pk__in=[z.pk for z in weg]).delete()
    namen = [str(z.kategorie) for z in weg]
    SyncProtokoll.objects.create(shop=shop, art="abgleich", meldung=(
        f"Kategorie im Shop gelöscht, Zuordnung entfernt: {', '.join(namen)}")[:500])
    return namen


def kategorien_abgleichen(shop, client) -> int:
    """Shop-Kategorien an den Online-Status der Kategorien in WaWOK anpassen. Nur Kategorien, die WaWOK zugeordnet hat;
    fremde Shop-Kategorien bleiben unberührt. Gibt die Zahl der umgeschalteten Kategorien zurück."""
    offline = Kategorie.offline_ids()
    bekannt = set(ShopKategorie.objects.filter(shop=shop).values_list("kategorie_id", flat=True))
    # nur Hauptkategorien über den Namen; Unterkategorien ordnet die KategorieKarte beim Senden über den Pfad zu
    neu = Kategorie.objects.filter(Q(artikel__shop_zuordnungen__shop=shop) | Q(artikel_weitere__shop_zuordnungen__shop=shop),
                                   eltern__isnull=True).exclude(pk__in=bekannt).distinct()
    shop_liste = None
    if neu:  # erst über den Namen (nur eindeutig), danach immer über die ID
        shop_liste = client.kategorien()
        karte = _nach_name(shop_liste)
        for k in neu:
            treffer = karte.get(k.name.strip().casefold(), [])
            if len(treffer) == 1:
                ShopKategorie.objects.get_or_create(shop=shop, kategorie=k, defaults={"kategorie_id_extern": treffer[0]})
    zu_aendern = [z for z in ShopKategorie.objects.filter(shop=shop) if z.im_shop_aktiv == (z.kategorie_id in offline)]
    if not zu_aendern:
        return 0
    # eine im Shop gelöschte Kategorie ließe das Umschalten scheitern: vorher tote Zuordnungen entfernen
    vorhanden = {e["id"] for e in (shop_liste if shop_liste is not None else client.kategorien())}
    if verwaiste_entfernen(shop, vorhanden):
        zu_aendern = [z for z in zu_aendern if z.kategorie_id_extern in vorhanden]
        if not zu_aendern:
            return 0
    client.kategorien_aktiv_setzen([(z.kategorie_id_extern, z.kategorie_id not in offline) for z in zu_aendern])
    for z in zu_aendern:
        z.im_shop_aktiv = z.kategorie_id not in offline
        z.save(update_fields=["im_shop_aktiv"])
    return len(zu_aendern)


def kategorie_texte(kategorie) -> dict:
    """Texte der Kategorie für Shopware; leere Felder fehlen (bleiben im Shop, wie sie sind)."""
    kurz = (kategorie.kurzbeschreibung or "").strip()
    werte = {"description": kurz if re.search(r"<[a-zA-Z]", kurz) else linebreaks(kurz, autoescape=True) if kurz else "",
             "metaTitle": (kategorie.meta_titel or "").strip()[:255], "keywords": (kategorie.keywords or "").strip()[:255],
             "metaDescription": (kategorie.meta_description or "").strip()[:255]}
    return {feld: wert for feld, wert in werte.items() if wert}


def kategorie_texte_senden(shop, client) -> int:
    """Kurzbeschreibung, Metatitel, Keywords und Meta-Description der zugeordneten Online-Kategorien an den Shop. Nur Änderungen
    gehen raus; ein in WaWOK geleertes Feld, das WaWOK vorher gesendet hat, wird im Shop geleert, Fremdes bleibt unberührt."""
    offline = Kategorie.offline_ids()
    payload, geaendert = [], []
    for z in ShopKategorie.objects.filter(shop=shop).exclude(kategorie_id__in=offline).select_related("kategorie"):
        neu, alt = kategorie_texte(z.kategorie), z.gesendete_texte or {}
        if neu == alt:
            continue
        eintrag = {"id": z.kategorie_id_extern, **neu, **{feld: None for feld in alt if feld not in neu}}
        payload.append(eintrag)
        z.gesendete_texte = neu
        geaendert.append(z)
    if not payload:
        return 0
    # Ein Upsert mit nur der ID würde eine im Shop gelöschte Kategorie ohne Namen neu anlegen wollen: vorher prüfen
    vorhanden = {e["id"] for e in client.kategorien()}
    if verwaiste_entfernen(shop, vorhanden):
        geaendert = [z for z in geaendert if z.kategorie_id_extern in vorhanden]
        payload = [e for e in payload if e["id"] in vorhanden]
    for i in range(0, len(payload), 100):
        client.kategorien_schreiben(payload[i:i + 100])
    ShopKategorie.objects.bulk_update(geaendert, ["gesendete_texte"])
    return len(payload)


def abgleichen(shop, client=None, alle=False) -> dict:
    """Bestände und Preise der Online-Artikel an den Shop melden; ohne 'alle' nur Änderungen seit dem letzten Abgleich."""
    client = client or ShopwareClient(shop)
    try:
        deaktiviert = nicht_mehr_online(shop, client, alle)
    except ShopFehler as fehler:  # Bestand und Preise müssen trotzdem raus; beim nächsten Abgleich wird erneut deaktiviert
        deaktiviert = []
        SyncProtokoll.objects.create(shop=shop, art="abgleich", erfolgreich=False, meldung=f"Deaktivieren fehlgeschlagen: {fehler}"[:500])
    try:
        kategorien_abgleichen(shop, client)
    except ShopFehler as fehler:  # beim nächsten Abgleich erneut
        SyncProtokoll.objects.create(shop=shop, art="abgleich", erfolgreich=False, meldung=f"Kategorien nicht umgeschaltet: {fehler}"[:500])
    try:
        kategorie_texte_senden(shop, client)
    except ShopFehler as fehler:  # gesendeter Stand bleibt unverändert: beim nächsten Abgleich erneut
        SyncProtokoll.objects.create(shop=shop, art="abgleich", erfolgreich=False, meldung=f"Kategorietexte nicht gesendet: {fehler}"[:500])
    regel_ok = regel_pruefen(shop, client)
    artikel = list(Artikel.objects.shop_sichtbar().filter(typ__in=["A", "G"]).select_related("steuersatz"))
    ids = client.produkt_ids([a.nummer for a in artikel])
    from .models import KatalogArtikel
    katalog_ids = set(KatalogArtikel.objects.filter(shop=shop).values_list("produkt_id", flat=True))
    ids = {n: i for n, i in ids.items() if i not in katalog_ids}  # gleiche Nummer im Katalog: erst „Artikeldaten senden“ legt neu an
    payload, vorgemerkt, nicht_im_shop = [], [], 0
    for a in artikel:
        produkt_id = ids.get(a.nummer)
        if not produkt_id:
            nicht_im_shop += 1
            continue
        zuordnung, _ = ShopArtikel.objects.get_or_create(shop=shop, artikel=a, defaults={"produkt_id": produkt_id})
        bestand_neu = meldebestand(shop, a)
        preis_netto, preis_brutto = verkaufspreis(shop, a)
        wieder_online = not zuordnung.im_shop_aktiv
        preis_kunde, brutto_kunde = kundenpreis(shop, a) if regel_ok else (None, zuordnung.gemeldeter_kundenpreis)
        geaendert = alle or wieder_online or zuordnung.gemeldeter_bestand != bestand_neu or zuordnung.gemeldeter_preis != preis_brutto \
            or zuordnung.gemeldeter_kundenpreis != brutto_kunde or zuordnung.produkt_id != produkt_id \
            or (preis_kunde is not None and zuordnung.gemeldete_regel != shop.regel_kunden_id)
        if not geaendert:
            continue
        eintrag = {"id": produkt_id}
        if wieder_online:
            eintrag["active"] = True
        if bestand_neu is not None:
            eintrag["stock"] = bestand_neu
        if preis_brutto is not None:
            eintrag["price"] = produktpreis(a, preis_netto, preis_brutto)
        if preis_kunde:
            eintrag["prices"] = [preis_kunde]
        payload.append(eintrag)
        vorgemerkt.append((zuordnung, produkt_id, bestand_neu, preis_brutto, brutto_kunde))
    # Fremde Preise im Shop bleiben unberührt: Neben ihnen entschiede die Menge zufällig, welcher Preis gilt
    eigene = {feste_id(shop, "kundenpreis", a.pk) for a in artikel}
    mit_preis = [e["id"] for e in payload if "prices" in e]
    belegt = {z["productId"] for z in client.produktpreise(mit_preis) if z["id"] not in eigene} if mit_preis else set()
    for e in payload:
        if e["id"] in belegt:
            del e["prices"]
    if payload:
        client.produkte_aktualisieren(payload)
    jetzt = timezone.now()
    entfallen = []
    for zuordnung, produkt_id, bestand_neu, preis_brutto, brutto_kunde in vorgemerkt:
        if brutto_kunde is None and zuordnung.gemeldeter_kundenpreis is not None:  # VK der Stufe entfallen: alten Kundenpreis nicht stehen lassen
            entfallen.append(zuordnung)
        elif produkt_id not in belegt:
            zuordnung.gemeldeter_kundenpreis = brutto_kunde
            zuordnung.gemeldete_regel = shop.regel_kunden_id if brutto_kunde is not None else ""
        zuordnung.produkt_id, zuordnung.gemeldeter_bestand, zuordnung.gemeldeter_preis, zuordnung.gesendet_am = produkt_id, bestand_neu, preis_brutto, jetzt
        zuordnung.im_shop_aktiv = True
        zuordnung.save(update_fields=["produkt_id", "gemeldeter_bestand", "gemeldeter_preis", "gemeldeter_kundenpreis", "gemeldete_regel", "gesendet_am", "im_shop_aktiv"])
    if entfallen:
        try:
            client.kundenpreise_loeschen([feste_id(shop, "kundenpreis", z.artikel_id) for z in entfallen])
            ShopArtikel.objects.filter(pk__in=[z.pk for z in entfallen]).update(gemeldeter_kundenpreis=None, gemeldete_regel="")
        except ShopFehler as fehler:  # gemeldeter Preis bleibt stehen, der nächste Abgleich versucht es erneut
            SyncProtokoll.objects.create(shop=shop, art="abgleich", erfolgreich=False, meldung=f"Kundenpreise nicht entfernt: {fehler}"[:500])
    for a in artikel:  # Varianten der PC-Systeme (wählbares Gehäuse): Bestand und Aufpreis je Variante
        if a.typ == "G" and ids.get(a.nummer):
            try:
                varianten.senden(shop, client, a, ids[a.nummer], regel_ok)
            except ShopFehler as fehler:
                SyncProtokoll.objects.create(shop=shop, art="abgleich", erfolgreich=False, meldung=f"Varianten {a.nummer}: {fehler}"[:500])
    shop.letzter_abgleich = jetzt
    shop.save(update_fields=["letzter_abgleich"])
    ergebnis = {"gesendet": len(payload), "nicht_im_shop": nicht_im_shop, "geprueft": len(artikel), "deaktiviert": len(deaktiviert), "kundenpreis_belegt": len(belegt)}
    SyncProtokoll.objects.create(shop=shop, art="abgleich", meldung=f"{ergebnis['gesendet']} Artikel gesendet, {nicht_im_shop} nicht im Shop gefunden, {len(artikel)} geprüft, {len(deaktiviert)} deaktiviert"
                                 + (f", {len(belegt)} ohne Kundenpreis, weil im Shop schon ein Preis mit Regel steht" if belegt else ""))
    return ergebnis


# ---- Artikeldaten (Texte, Bilder, neue Artikel) ------------------------------------------------------

def feste_id(shop, art: str, schluessel) -> str:
    """Gleichbleibende Shopware-ID, damit ein wiederholter oder abgebrochener Lauf nichts doppelt anlegt."""
    return uuid.uuid5(uuid.NAMESPACE_URL, f"wwok/{shop.pk}/{art}/{schluessel}").hex


def beschreibung(artikel) -> str:
    """Shopware erwartet HTML; reiner Text bekommt Absätze. Kurzbeschreibung (z. B. aus dem SEO-Import) steht oben, darunter die
    erweiterte Bezeichnung, wenn sie nicht schon in der Kurzbeschreibung steht (Wunsch des Nutzers 10.12.2026), dann die Bestandteile."""
    def html(text):
        text = (text or "").strip()
        return text if re.search(r"<[a-zA-Z]", text) else linebreaks(text, autoescape=True) if text else ""

    kurz, lang = (artikel.kurzbeschreibung or "").strip(), (artikel.bezeichnung_erweitert or "").strip()
    if lang and kurz and " ".join(lang.split()).lower() in " ".join(kurz.split()).lower():
        lang = ""  # steht schon in der Kurzbeschreibung
    return "\n\n".join(teil for teil in (html(kurz), html(lang), bestandteile(artikel)) if teil)


def bestandteile(artikel) -> str:
    """Komponenten eines Gruppenartikels als Liste für die Shop-Beschreibung: Menge und Bezeichnung, ohne Einzelpreise."""
    if artikel.typ != "G":
        return ""
    zeilen = [f"<li>{f'{k.menge.normalize():f}'.replace('.', ',')} × {escape(k.bezeichnung)}</li>"
              for k in sorted(artikel.komponenten.all(), key=lambda k: (k.reihenfolge, k.pk))]
    return "<p><strong>Bestandteile:</strong></p>\n<ul>" + "".join(zeilen) + "</ul>" if zeilen else ""


def produktdaten(artikel) -> dict:
    """Felder fürs Produkt. Was in WaWOK leer ist, fehlt hier und bleibt im Shop, wie es ist."""
    werte = {
        "name": artikel.bezeichnung, "description": beschreibung(artikel), "ean": artikel.ean,
        "manufacturerNumber": artikel.herstellernummer, "metaTitle": artikel.meta_titel[:255],
        "metaDescription": artikel.meta_description[:255], "keywords": artikel.meta_keywords[:255],
        "customSearchKeywords": [w.strip() for w in re.split(r"[,;\n]", artikel.keywords) if w.strip()],
    }
    if artikel.typ == "G":  # Gruppenartikel sind im Shop immer bestellbar, unabhängig vom Bestand der Komponenten
        werte["isCloseout"] = False
    if artikel.gewicht_kg is not None:
        werte["weight"] = float(artikel.gewicht_kg)
    for feld, wert in (("length", artikel.laenge_cm), ("width", artikel.breite_cm), ("height", artikel.hoehe_cm)):
        if wert is not None:
            werte[feld] = float(wert * 10)  # Shopware rechnet in Millimetern
    return {feld: wert for feld, wert in werte.items() if wert not in ("", [])}


def _nach_name(eintraege) -> dict:
    """Name klein → IDs; ein doppelter Name bleibt erkennbar, damit nichts falsch zugeordnet wird."""
    karte = {}
    for e in eintraege:
        if (e.get("name") or "").strip():
            karte.setdefault(e["name"].strip().casefold(), []).append(e["id"])
    return karte


class KategorieKarte:
    """Shop-Kategorien eines Laufs (Issue 59): Zuordnung über die gespeicherte Zuordnung, sonst über den Pfad ab der
    Hauptnavigation des Verkaufskanals; fehlende Kategorien werden samt fehlender Eltern angelegt. Nur online
    Kategorien, nur beim Senden eines Online-Artikels. Umbenennen/Verschieben in WaWOK wird nur für Kategorien
    nachgezogen, die WaWOK selbst angelegt hat; fremde Shop-Kategorien bleiben unberührt."""

    def __init__(self, shop, client, ergebnis):
        self.shop, self.client, self.ergebnis = shop, client, ergebnis
        liste = client.kategorien()
        self.eintraege = {e["id"]: {"name": (e.get("name") or "").strip(), "eltern": e.get("parentId") or ""} for e in liste}
        self.inaktiv = {e["id"] for e in liste if e.get("active") is False}
        verwaiste_entfernen(shop, self.eintraege)  # im Shop gelöschte Kategorien: Zuordnung weg, dann über den Pfad neu
        self.zuordnung = {z.kategorie_id: z for z in ShopKategorie.objects.filter(shop=shop)}
        self.offline = Kategorie.offline_ids()
        self._wurzel, self.fertig = None, {}

    def wurzel(self) -> str:
        if self._wurzel is None:
            self._wurzel = self.client.navigationswurzel()
        return self._wurzel

    def _kinder(self, eltern, name) -> list:
        n = name.casefold()
        return [i for i, e in self.eintraege.items() if e["eltern"] == eltern and e["name"].casefold() == n]

    def _ueberall(self, name) -> list:  # ohne Shop-Kategorien, die schon einer anderen WaWOK-Kategorie gehören
        n, vergeben = name.casefold(), {z.kategorie_id_extern for z in self.zuordnung.values()}
        return [i for i, e in self.eintraege.items() if e["name"].casefold() == n and i not in vergeben]

    def _merken(self, k, ext, angelegt=False):
        angelegt = angelegt or ext == feste_id(self.shop, "kategorie", k.pk)  # auch nach zurückgerolltem Artikel erkennbar
        z, _ = ShopKategorie.objects.update_or_create(shop=self.shop, kategorie=k, defaults={"kategorie_id_extern": ext, "angelegt": angelegt})
        self.zuordnung[k.pk] = z

    def id_fuer(self, k, tiefe=0) -> str:
        """Shop-ID der Kategorie; "" = nicht zuzuordnen (mehrdeutig, offline oder Fehler)."""
        if k.pk in self.fertig:
            return self.fertig[k.pk]
        self.fertig[k.pk] = ext = self._ermitteln(k, tiefe)
        return ext

    def _ermitteln(self, k, tiefe) -> str:
        if k.pk in self.offline or tiefe > 10:
            return ""
        name = k.name.strip()
        eltern = k.eltern
        z = self.zuordnung.get(k.pk)
        if z and z.kategorie_id_extern in self.eintraege:  # bekannt: über die ID, nie mehr über den Namen
            if z.angelegt:
                self._nachziehen(k, z.kategorie_id_extern, eltern, tiefe)
            return z.kategorie_id_extern
        eltern_ext = self.id_fuer(eltern, tiefe + 1) if eltern else self.wurzel()
        if eltern and not eltern_ext:
            return ""
        treffer = self._treffer(k, eltern_ext)
        if len(treffer) == 1:
            self._merken(k, treffer[0])
            return treffer[0]
        if treffer:  # gleichnamig doppelt auf derselben Ebene im Shop: nichts anlegen, nichts raten
            self.ergebnis["kategorie_fehlt"].add(str(k))
            return ""
        ext = feste_id(self.shop, "kategorie", k.pk)  # gleichbleibend: ein wiederholter Lauf legt nichts doppelt an
        try:
            self.client.kategorien_schreiben([{"id": ext, "name": name, "parentId": eltern_ext, "active": True, "visible": True,
                                               "type": "page", "displayNestedProducts": True}])
        except ShopFehler as fehler:
            self.ergebnis["fehler"].append(f"Kategorie {k}: {fehler}")
            return ""
        self.eintraege[ext] = {"name": name, "eltern": eltern_ext}
        self._merken(k, ext, angelegt=True)
        self.ergebnis["kategorie_neu"].append(str(k))
        return ext

    def _treffer(self, k, eltern_ext) -> list:
        """Gleichnamige Shop-Kategorien unter der Elternkategorie."""
        name = k.name.strip()
        treffer = self._kinder(eltern_ext, name)
        if not treffer and not k.eltern_id:  # Hauptkategorie: wie bisher auch anderswo im Shop, wenn der Name dort eindeutig ist;
            anderswo = self._ueberall(name)  # mehrere gleichnamige anderswo (z. B. „Kabel“ unter Audio und Netzwerk):
            treffer = anderswo if len(anderswo) == 1 else []  # eigene Hauptkategorie anlegen statt raten
        return treffer

    def stand(self, k, tiefe=0) -> tuple:
        """(Stand, Shop-ID, Kandidaten), ohne etwas zu schreiben. Stand: zugeordnet, eindeutig (wird beim Senden
        zugeordnet), fehlt (wird beim Senden angelegt), doppelt (Auswahl nötig), eltern (erst die Oberkategorie klären)."""
        z = self.zuordnung.get(k.pk)
        if z and z.kategorie_id_extern in self.eintraege:
            return "zugeordnet", z.kategorie_id_extern, []
        if tiefe > 10:
            return "eltern", "", []
        if k.eltern_id:
            stand_eltern, eltern_ext, _ = self.stand(k.eltern, tiefe + 1)
            if stand_eltern == "fehlt":  # wird samt Oberkategorie angelegt
                return "fehlt", "", []
            if not eltern_ext:
                return "eltern", "", []
        else:
            eltern_ext = self.wurzel()
        treffer = self._treffer(k, eltern_ext)
        if len(treffer) == 1:
            return "eindeutig", treffer[0], []
        return ("doppelt", "", treffer) if treffer else ("fehlt", "", [])

    def pfad(self, ext) -> str:
        """Pfad der Shop-Kategorie ab der Hauptnavigation, z. B. „Hardware › Notebooks“."""
        namen, gesehen = [], set()
        while ext in self.eintraege and ext not in gesehen and ext != self._wurzel:
            gesehen.add(ext)
            namen.append(self.eintraege[ext]["name"] or "(ohne Namen)")
            ext = self.eintraege[ext]["eltern"]
        return " › ".join(reversed(namen))

    def _nachziehen(self, k, ext, eltern, tiefe):
        """Von WaWOK angelegte Kategorie: Name und Elternkategorie wie in WaWOK."""
        eltern_ext = self.id_fuer(eltern, tiefe + 1) if eltern else self.wurzel()
        if not eltern_ext:
            return
        jetzt, soll = self.eintraege[ext], {"name": k.name.strip(), "eltern": eltern_ext}
        if jetzt == soll:
            return
        try:
            self.client.kategorien_schreiben([{"id": ext, "name": soll["name"], "parentId": soll["eltern"]}])
        except ShopFehler as fehler:
            self.ergebnis["fehler"].append(f"Kategorie {k}: {fehler}")
            return
        self.eintraege[ext] = soll
        self.ergebnis["kategorie_geaendert"].append(str(k))


def kategorien_stand(shop, client=None) -> list:
    """Für die Seite „Shop-Kategorien“: jede wirksam online Kategorie und was ihr im Shop entspricht. Schreibt nichts in den Shop (entfernt nur Zuordnungen zu dort gelöschten Kategorien)."""
    karte = KategorieKarte(shop, client or ShopwareClient(shop), {})
    karte.wurzel()
    zeilen = []
    for k in sorted(Kategorie.objects.exclude(pk__in=karte.offline).select_related("eltern__eltern__eltern"), key=lambda k: str(k).casefold()):
        stand, ext, kandidaten = karte.stand(k)
        zeilen.append({"kategorie": k, "stand": stand, "ext": ext, "pfad": karte.pfad(ext) if ext else "",
                       "kandidaten": [{"id": i, "pfad": karte.pfad(i), "inaktiv": i in karte.inaktiv} for i in kandidaten]})
    return zeilen


def kategorien_uebernehmen(shop, client=None) -> dict:
    """Erstabgleich ohne Artikel: alle Online-Kategorien, die es im Shop eindeutig gibt, fest zuordnen. Im Shop wird
    nichts angelegt und nichts geändert; fehlende und mehrfach vorhandene bleiben offen."""
    karte = KategorieKarte(shop, client or ShopwareClient(shop), {})
    karte.wurzel()
    ergebnis = {"zugeordnet": 0, "schon": 0, "fehlt": 0, "offen": 0}
    kategorien = sorted(Kategorie.objects.exclude(pk__in=karte.offline).select_related("eltern__eltern__eltern"), key=lambda k: str(k).casefold())
    for k in kategorien:  # Oberkategorien stehen im Pfad vor ihren Unterkategorien
        stand, ext, _ = karte.stand(k)
        if stand == "eindeutig":
            karte._merken(k, ext)
            ergebnis["zugeordnet"] += 1
        else:
            ergebnis[{"zugeordnet": "schon", "fehlt": "fehlt"}.get(stand, "offen")] += 1
    SyncProtokoll.objects.create(shop=shop, art="artikeldaten", meldung=(
        f"Kategorien abgeglichen: {ergebnis['zugeordnet']} neu zugeordnet, {ergebnis['schon']} waren schon zugeordnet, "
        f"{ergebnis['fehlt']} fehlen im Shop, {ergebnis['offen']} offen"))
    return ergebnis


def kategorie_zuordnen(shop, kategorie, ext, client=None):
    """Von Hand festlegen, welche Shop-Kategorie zu einer Kategorie gehört; danach gilt immer diese ID."""
    ext = (ext or "").strip()
    if not ext:
        raise ShopFehler("Bitte eine Shop-Kategorie auswählen oder ihre ID eintragen.")
    karte = KategorieKarte(shop, client or ShopwareClient(shop), {})
    if kategorie.pk in karte.offline:
        raise ShopFehler(f"Die Kategorie „{kategorie}“ ist nicht online.")
    if ext not in karte.eintraege:
        raise ShopFehler(f"Eine Kategorie mit der ID {ext} gibt es im Shop nicht.")
    andere = ShopKategorie.objects.filter(shop=shop, kategorie_id_extern=ext).exclude(kategorie=kategorie).select_related("kategorie").first()
    if andere:
        raise ShopFehler(f"Diese Shop-Kategorie ist schon „{andere.kategorie}“ zugeordnet.")
    karte.wurzel()
    ShopKategorie.objects.update_or_create(shop=shop, kategorie=kategorie, defaults={
        "kategorie_id_extern": ext, "angelegt": ext == feste_id(shop, "kategorie", kategorie.pk)})
    return karte.pfad(ext)


def _hersteller_id(shop, client, karte, name) -> str:
    schluessel = name.strip().casefold()
    if schluessel not in karte:
        hersteller_id = feste_id(shop, "hersteller", schluessel)
        client.hersteller_anlegen(hersteller_id, name)
        karte[schluessel] = [hersteller_id]
    return karte[schluessel][0]


def _bilder_lesen(artikel):
    """Dateien der Bilder. Fehlt eine, gibt es None: Dann bleibt im Shop alles, wie es ist, statt Bilder zu verlieren."""
    dateien, hinweise = [], []
    for b in artikel.bilder.all():
        endung = os.path.splitext(b.bild.name)[1].lstrip(".").lower()
        if endung not in BILDTYPEN:
            hinweise.append(f"Bild {b.bild.name}: Dateityp nicht unterstützt")
            continue
        try:
            with b.bild.open("rb") as datei:
                dateien.append((b, endung, datei.read()))
        except OSError:
            return None, [f"Bild {b.bild.name}: Datei fehlt, Bilder bleiben im Shop unverändert"]
    return dateien, hinweise


def _artikel_senden(shop, client, a, z, produkt_id, lauf, alle) -> str:
    """Sendet einen Artikel und gibt zurück, was geschehen ist (Schlüssel im Ergebnis des Laufs)."""
    if produkt_id and produkt_id in lauf.get("katalog_ids", ()):
        # Die Nummer gehört im Shop einem Katalogartikel (z. B. Kosatec-Herstellernummer 25021 = PC-System 25021, Meldung des
        # Nutzers 18.12.2026): sonst überschriebe WaWOK das fremde Produkt und erbte dessen Bilder, Hersteller und Kategorie.
        # Der Katalog darf diese Nummer ohnehin nicht führen (gewuenscht() schließt Artikelnummern aus): Produkt löschen, neu anlegen.
        from .models import KatalogArtikel
        client.produkt_loeschen(produkt_id)
        KatalogArtikel.objects.filter(shop=shop, produkt_id=produkt_id).delete()
        lauf["katalog_ids"].discard(produkt_id)
        if z is not None and z.produkt_id == produkt_id:
            z.delete()
            z = None
        lauf["ergebnis"].setdefault("katalog_ersetzt", []).append(a.nummer)
        produkt_id = None
    nummer_geaendert = False
    if not produkt_id and z and client.produkt_vorhanden(z.produkt_id):  # Artikelnummer wurde in WaWOK geändert
        produkt_id, nummer_geaendert = z.produkt_id, True
    anderes_produkt = bool(z) and z.produkt_id != produkt_id  # im Shop gelöscht oder neu angelegt: seine Bilder sind weg
    daten = produktdaten(a)
    if nummer_geaendert:
        daten["productNumber"] = a.nummer
    # Haupt- und weitere Kategorien; offline oder nicht zuzuordnende fehlen, fehlende werden angelegt
    kategorie_ids, unklar = [], False
    if lauf.get("offline_kategorien") is None:  # einmal je Lauf
        from apps.stammdaten.models import Kategorie
        lauf["offline_kategorien"] = set(Kategorie.offline_ids())
    for k in ([a.kategorie] if a.kategorie_id else []) + list(a.weitere_kategorien.all()):
        ext = lauf["kategorien"].id_fuer(k)
        if ext and ext not in kategorie_ids:
            kategorie_ids.append(ext)
        elif not ext and k.pk not in lauf["offline_kategorien"]:
            unklar = True  # online, aber gerade nicht zuzuordnen (API-Fehler, doppelter Name): dann nichts im Shop entfernen
    kategorie_id = kategorie_ids[0] if kategorie_ids else ""
    herstellername = a.hersteller_id and a.hersteller.name or ""
    grund, grund_hinweis = {}, ""
    if a.grundpreis_faktor and a.grundpreis_einheit.strip():
        if lauf.get("einheiten") is None:  # nur bei Artikeln mit Grundpreis und nur einmal je Lauf
            lauf["einheiten"] = client.einheiten()
        grund = grundpreis_felder(a, lauf["einheiten"])
        if not grund:
            grund_hinweis = f"Grundpreis nicht gesendet: Einheit „{a.grundpreis_einheit}“ gibt es im Shop nicht"
    zusatz = {}  # nur wenn vorhanden, damit sich der Stand bisheriger Artikel nicht ändert
    if len(kategorie_ids) > 1:
        zusatz["weitere"] = kategorie_ids[1:]
    if grund:
        zusatz["grundpreis"] = grund
    if a.uvp:
        zusatz["uvp"] = str(a.uvp)
    # Filtermerkmale (Eigenschaften) für Artikel in den Kategorien mit Filtermerkmalen
    merkmal_werte = merkmale.fuer_artikel(a) if merkmale.artikel_im_bereich(shop, a, lauf) else {}
    merkmal_ids = merkmale.option_ids(shop, merkmal_werte)
    merkmal_alt = list(z.merkmal_ids) if z and not anderes_produkt else []
    merkmale_neu = set(merkmal_ids) != set(merkmal_alt)
    if merkmal_ids:
        zusatz["merkmale"] = merkmal_ids
    stand = hashlib.sha256(json.dumps([daten, kategorie_id, herstellername] + ([zusatz] if zusatz else []), sort_keys=True).encode()).hexdigest()
    bilder_stand = hashlib.sha256(json.dumps([(b.pk, b.bild.name) for b in a.bilder.all()]).encode()).hexdigest()
    teilstand = "~" + bilder_stand[:63]  # Zeitlimit mitten in den Bildern: Der nächste Lauf lädt nur den Rest
    bilder_neu = alle or not z or anderes_produkt or z.bilder_stand != bilder_stand
    preis_netto, preis_brutto = verkaufspreis(shop, a)
    werte_senden = False  # Bestand und Preise eines vorhandenen Produkts, nach denselben Regeln wie „Bestand & Preise senden“
    if produkt_id:
        bestand_da = meldebestand(shop, a)
        preis_kunde, brutto_kunde = kundenpreis(shop, a) if lauf["regel_ok"] else (None, z.gemeldeter_kundenpreis if z else None)
        werte_senden = alle or not z or anderes_produkt or z.gemeldeter_bestand != bestand_da or z.gemeldeter_preis != preis_brutto \
            or z.gemeldeter_kundenpreis != brutto_kunde or (preis_kunde is not None and z.gemeldete_regel != shop.regel_kunden_id)
    if produkt_id and z and z.daten_stand == stand and not bilder_neu and not werte_senden and not merkmale_neu:
        return "unveraendert"
    if not produkt_id and not preis_brutto:  # ohne Preis oder mit 0 € nicht sichtbar anlegen
        return "ohne_preis"
    eintrag = {**daten, "id": produkt_id or feste_id(shop, "produkt", a.pk)}
    if herstellername:
        eintrag["manufacturerId"] = _hersteller_id(shop, client, lauf["hersteller"], herstellername)
    if kategorie_ids:
        eintrag["categories"] = [{"id": i} for i in kategorie_ids]
    eintrag.update(grund)
    if merkmal_ids:
        merkmale.gruppen_senden(shop, client, merkmal_werte, lauf)
        eintrag["properties"] = [{"id": i} for i in merkmal_ids]
    if produkt_id and z and z.daten_stand != stand and (z.daten_stand or a.uvp) and preis_brutto is not None:
        eintrag["price"] = produktpreis(a, preis_netto, preis_brutto)  # UVP als Listenpreis folgt der Änderung, auch wenn der Preis gleich blieb
    bestand_neu = None
    if not produkt_id:  # Neuanlage: Shopware verlangt Steuer, Preis, Bestand und Nummer
        steuer_id = lauf["steuern"].get(a.steuersatz.prozent.normalize())
        if not steuer_id:
            raise ShopFehler(f"Steuersatz {a.steuersatz.prozent} % fehlt im Shop.")
        bestand_neu = meldebestand(shop, a) or 0
        eintrag.update({"productNumber": a.nummer, "taxId": steuer_id, "stock": bestand_neu, "active": True,
                        "isCloseout": a.typ != "G",  # Lagerartikel: nur verfügbarer Bestand bestellbar, Schutz vor Doppelverkauf
                        "price": produktpreis(a, preis_netto, preis_brutto),
                        "visibilities": [{"id": feste_id(shop, "sichtbar", a.pk), "salesChannelId": client.verkaufskanal(), "visibility": 30}]})
        preis_kunde, brutto_kunde = kundenpreis(shop, a) if lauf["regel_ok"] else (None, None)
        if preis_kunde:
            eintrag["prices"] = [preis_kunde]
    belegt = False
    if werte_senden:
        if bestand_da is not None:
            eintrag["stock"] = bestand_da
        if preis_brutto is not None:
            eintrag["price"] = produktpreis(a, preis_netto, preis_brutto)
        if preis_kunde:  # fremder Preis mit Regel im Shop bleibt unberührt, dann kein Kundenpreis von WaWOK
            belegt = any(p["id"] != preis_kunde["id"] for p in client.produktpreise([produkt_id]))
            if not belegt:
                eintrag["prices"] = [preis_kunde]
    bisher = list(z.bild_ids) if z and not anderes_produkt else []
    neue_bilder, hinweise = bisher, []
    bilder_erledigt, teilweise = True, False
    if bilder_neu and a.bilder.all() and produkt_id and not bisher:
        eigene = {feste_id(shop, "produktbild", b.pk) for b in a.bilder.all()}
        if set(client.produktbild_ids(produkt_id)) - eigene:
            bilder_neu = False  # im Shop gepflegte Galerie nicht verdoppeln
    if bilder_neu:
        dateien, hinweise = _bilder_lesen(a)
        bilder_erledigt = dateien is not None
        if bilder_erledigt:
            eintraege, hochgeladen = [], 0
            fortsetzen = bool(z) and z.bilder_stand == teilstand
            for b, endung, inhalt in dateien:
                if hochgeladen and time.monotonic() > lauf["ende"]:  # mindestens ein Bild je Lauf, sonst käme der Artikel nie durch
                    teilweise = True
                    break
                bild_id, medien_id = feste_id(shop, "produktbild", b.pk), feste_id(shop, "medien", b.pk)
                if not (fortsetzen and bild_id in bisher):
                    client.bild_hochladen(medien_id, f"wwok-{shop.pk}-{b.pk}", endung, inhalt)
                    hochgeladen += 1
                eintraege.append({"id": bild_id, "mediaId": medien_id, "position": b.position})
            if eintraege:
                eintrag["media"], eintrag["coverId"] = eintraege, eintraege[0]["id"]
            neue_bilder = [e["id"] for e in eintraege]
    client.produkte_aktualisieren([eintrag])
    merkmale.entfernen(client, eintrag["id"], merkmal_alt, merkmal_ids)
    if not teilweise:
        for bild_id in bisher:
            if bild_id not in neue_bilder:
                client.produktbild_loeschen(eintrag["id"], bild_id)
    else:
        neue_bilder = neue_bilder + [bild_id for bild_id in bisher if bild_id not in neue_bilder]
        lauf["ergebnis"]["offen"] += 1
    bisherige_kategorie = z.kategorie_id if z else ""
    bisherige = list(dict.fromkeys(([bisherige_kategorie] if bisherige_kategorie else []) + (list(z.kategorie_ids) if z else [])))
    if unklar:  # nichts entfernen und die bisherigen merken: der nächste Lauf entscheidet mit vollständiger Zuordnung
        kategorie_ids = list(dict.fromkeys(kategorie_ids + bisherige))
    elif kategorie_ids:  # nur die entfernen, die WaWOK selbst zugeordnet hat und die nicht mehr gelten
        for alt in bisherige:
            if alt not in kategorie_ids:
                client.kategorie_entfernen(eintrag["id"], alt)
    werte = {"produkt_id": eintrag["id"], "daten_stand": stand, "bild_ids": neue_bilder, "gesendet_am": timezone.now(),
             "bilder_stand": teilstand if teilweise else bilder_stand if bilder_erledigt else (z.bilder_stand if z else ""),
             "kategorie_id": kategorie_id or bisherige_kategorie,
             "kategorie_ids": kategorie_ids or bisherige, "merkmal_ids": merkmal_ids}
    if grund_hinweis:
        hinweise = hinweise + [grund_hinweis]
    if not produkt_id:
        werte.update(gemeldeter_bestand=bestand_neu, gemeldeter_preis=preis_brutto, gemeldeter_kundenpreis=brutto_kunde,
                     gemeldete_regel=shop.regel_kunden_id if brutto_kunde is not None else "")
    elif werte_senden:
        werte.update(gemeldeter_bestand=bestand_da, gemeldeter_preis=preis_brutto)
        if brutto_kunde is None and z and z.gemeldeter_kundenpreis is not None:  # VK der Stufe entfallen: alten Kundenpreis entfernen
            client.kundenpreise_loeschen([feste_id(shop, "kundenpreis", a.pk)])
            werte.update(gemeldeter_kundenpreis=None, gemeldete_regel="")
        elif not belegt:
            werte.update(gemeldeter_kundenpreis=brutto_kunde, gemeldete_regel=shop.regel_kunden_id if brutto_kunde is not None else "")
    ShopArtikel.objects.update_or_create(shop=shop, artikel=a, defaults=werte)
    lauf["ergebnis"]["fehler"] += [f"{a.nummer}: {h}" for h in hinweise]
    return "aktualisiert" if produkt_id else "neu"


def _offline_einzeln(shop, client, nummer) -> dict:
    """„Artikeldaten senden“ für einen Artikel, der nicht (mehr) im Shop stehen soll: dort deaktivieren."""
    if not Artikel.objects.filter(nummer=nummer).exists():
        raise ShopFehler(f"Artikel {nummer} gibt es nicht.")
    if not ShopArtikel.objects.filter(shop=shop, artikel__nummer=nummer).exists():
        raise ShopFehler(f"Artikel {nummer} ist nicht online. WaWOK hat ihn nie an diesen Shop gemeldet; steht er dort, bitte im Shop deaktivieren.")
    try:
        vorhanden = nicht_mehr_online(shop, client, nummer=nummer)
    except ShopFehler as fehler:
        SyncProtokoll.objects.create(shop=shop, art="artikeldaten", erfolgreich=False, meldung=f"Deaktivieren fehlgeschlagen: {fehler}"[:500])
        raise
    if not vorhanden:
        raise ShopFehler(f"Artikel {nummer} ist nicht online; im Shop gibt es das Produkt nicht mehr.")
    ergebnis = {"neu": 0, "aktualisiert": 0, "unveraendert": 0, "ohne_preis": 0, "offen": 0, "fehler": [], "kategorie_fehlt": set(),
                "kategorie_neu": [], "kategorie_geaendert": [], "deaktiviert": 1}
    SyncProtokoll.objects.create(shop=shop, art="artikeldaten", meldung=f"Artikel {nummer} ist nicht online: im Shop deaktiviert")
    return ergebnis


def artikeldaten_senden(shop, client=None, alle=False, nummer="", zeitlimit=ZEITLIMIT_TAKT) -> dict:
    """Texte, Maße, Hersteller, Kategorie, Bilder, Bestand und Preise der Online-Artikel senden und fehlende Artikel
    sichtbar anlegen. Ohne 'alle' nur Geänderte. Nach dem Zeitlimit endet der Lauf; der nächste macht beim Rest weiter."""
    client = client or ShopwareClient(shop)
    client.wartezeit = min(zeitlimit, client.wartezeit)
    ende = time.monotonic() + zeitlimit
    shop.letzter_artikelabgleich = timezone.now()  # gleich zu Beginn, damit der nächste Zeitplan-Aufruf nicht parallel startet
    shop.save(update_fields=["letzter_artikelabgleich"])
    artikel = Artikel.objects.shop_sichtbar().filter(typ__in=["A", "G"]) \
        .select_related("steuersatz", "kategorie", "hersteller").prefetch_related("bilder", "komponenten__komponente", "komponenten__preislistenartikel", "weitere_kategorien")
    if nummer:
        artikel = artikel.filter(nummer=nummer)
        if not artikel:
            return _offline_einzeln(shop, client, nummer)
    artikel = list(artikel)
    deaktiviert = []
    if not nummer:  # wie bei „Bestand & Preise senden“: was offline gesetzt wurde, im Shop abschalten
        try:
            deaktiviert = nicht_mehr_online(shop, client, alle)
        except ShopFehler as fehler:  # die Artikeldaten müssen trotzdem raus; der nächste Lauf versucht es erneut
            SyncProtokoll.objects.create(shop=shop, art="artikeldaten", erfolgreich=False, meldung=f"Deaktivieren fehlgeschlagen: {fehler}"[:500])
    zuordnungen = {z.artikel_id: z for z in ShopArtikel.objects.filter(shop=shop)}
    if alle:  # zuletzt Gesendete ans Ende, damit wiederholte Läufe mit Zeitlimit alle Artikel erreichen
        def zuletzt(a):
            z = zuordnungen.get(a.pk)
            return (1, z.gesendet_am) if z and z.gesendet_am else (0, timezone.now())
        artikel.sort(key=zuletzt)
    try:
        ids = client.produkt_ids([a.nummer for a in artikel])
        ergebnis = {"neu": 0, "aktualisiert": 0, "unveraendert": 0, "ohne_preis": 0, "offen": 0, "fehler": [], "kategorie_fehlt": set(),
                    "kategorie_neu": [], "kategorie_geaendert": [], "deaktiviert": len(deaktiviert)}
        from .models import KatalogArtikel
        lauf = {"kategorien": KategorieKarte(shop, client, ergebnis), "hersteller": _nach_name(client.hersteller()), "ergebnis": ergebnis,
                "katalog_ids": set(KatalogArtikel.objects.filter(shop=shop).values_list("produkt_id", flat=True)),
                "steuern": {Decimal(str(s["taxRate"])).normalize(): s["id"] for s in client.steuern()}, "ende": ende,
                "regel_ok": regel_pruefen(shop, client)}
    except ShopFehler as fehler:
        SyncProtokoll.objects.create(shop=shop, art="artikeldaten", erfolgreich=False, meldung=str(fehler)[:500])
        raise
    for stelle, a in enumerate(artikel):
        if time.monotonic() > ende:
            ergebnis["offen"] += len(artikel) - stelle
            break
        try:
            with transaction.atomic():
                ergebnis[_artikel_senden(shop, client, a, zuordnungen.get(a.pk), ids.get(a.nummer), lauf, alle)] += 1
                if a.typ == "G":  # PC-System mit Gehäuseauswahl: Varianten unter dem Hauptprodukt
                    z = ShopArtikel.objects.filter(shop=shop, artikel=a).first()
                    if z is not None:
                        ergebnis["varianten"] = ergebnis.get("varianten", 0) + varianten.senden(shop, client, a, z.produkt_id, lauf["regel_ok"])
        except ShopFehler as fehler:
            ergebnis["fehler"].append(f"{a.nummer}: {fehler}")
            lauf["kategorien"].fertig.clear()  # die Transaktion des Artikels ist zurückgerollt: Zuordnungen neu ermitteln
            lauf["kategorien"].zuordnung = {z.kategorie_id: z for z in ShopKategorie.objects.filter(shop=shop)}
    try:  # Kategorien, die dieser Lauf erst zugeordnet oder angelegt hat, bekommen ihre Texte gleich mit
        ergebnis["kategorie_texte"] = kategorie_texte_senden(shop, client)
    except ShopFehler as fehler:
        ergebnis["fehler"].append(f"Kategorietexte: {fehler}")
    if ergebnis["offen"] and shop.artikeldaten_takt:  # beim nächsten Zeitplan-Aufruf weitermachen, nicht erst nach dem Takt
        shop.letzter_artikelabgleich = timezone.now() - timedelta(minutes=shop.artikeldaten_takt)
        shop.save(update_fields=["letzter_artikelabgleich"])
    SyncProtokoll.objects.create(shop=shop, art="artikeldaten", erfolgreich=not ergebnis["fehler"], meldung=artikeldaten_meldung(ergebnis)[:500])
    return ergebnis


def artikeldaten_meldung(e: dict) -> str:
    teile = [f"{e['neu']} neu angelegt, {e['aktualisiert']} aktualisiert, {e['unveraendert']} unverändert"]
    if e["ohne_preis"]:
        teile.append(f"{e['ohne_preis']} ohne Preis nicht angelegt")
    if e["offen"]:
        teile.append(f"{e['offen']} noch offen, nächster Lauf macht weiter")
    if e.get("kategorie_neu"):
        teile.append(f"{len(e['kategorie_neu'])} Kategorie(n) im Shop angelegt: " + ", ".join(e["kategorie_neu"]))
    if e.get("kategorie_geaendert"):
        teile.append("Kategorie im Shop angepasst: " + ", ".join(e["kategorie_geaendert"]))
    if e.get("deaktiviert"):
        teile.append(f"{e['deaktiviert']} im Shop deaktiviert, weil nicht mehr online")
    if e.get("kategorie_texte"):
        teile.append(f"Texte von {e['kategorie_texte']} Kategorie(n) gesendet")
    if e.get("katalog_ersetzt"):
        teile.append("Katalogprodukt mit gleicher Nummer im Shop gelöscht und eigenen Artikel neu angelegt: " + ", ".join(e["katalog_ersetzt"]))
    if e["kategorie_fehlt"]:
        teile.append("Kategorie nicht zugeordnet, weil es sie im Shop auf derselben Ebene mehrfach gibt (unter Shops → "
                     "„Kategorien zuordnen“ die richtige auswählen): " + ", ".join(sorted(e["kategorie_fehlt"])))
    if e["fehler"]:
        teile.append(f"{len(e['fehler'])} Probleme: " + "; ".join(e["fehler"][:3]))
    return ", ".join(teile)


def artikeldaten_faellig(shop, jetzt=None) -> bool:
    if not shop.artikeldaten_takt:
        return False
    jetzt = jetzt or timezone.now()
    return not shop.letzter_artikelabgleich or jetzt - shop.letzter_artikelabgleich >= timedelta(minutes=shop.artikeldaten_takt)
