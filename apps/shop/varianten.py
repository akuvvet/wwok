"""
Shopware-Varianten für PC-Systeme mit Gehäuseauswahl (Entscheidung des Nutzers 17.12.2026, Version 0.62.23).

Das System bleibt das Hauptprodukt (Nummer wie in WaWOK); darunter legt WaWOK je Gehäuse eine Variante an:
- „<Nummer>-S“: Standardgehäuse zum Systempreis,
- „<Nummer>-G<Gehäusenummer>“: gewähltes Gehäuse mit Aufpreis und dem Hauptbild des Gehäuseartikels.
Eigenschaft im Shop: „Gehäuse“, je Gehäuse eine Option. Bestand je Variante: kleinster Lieferantenbestand mit diesem Gehäuse
abzüglich Sicherheitsbestand. Aktiv/inaktiv erben die Varianten vom Hauptprodukt. Entfällt die Auswahl, löscht WaWOK seine
Varianten wieder; der Bestellabruf findet System und Gehäuse über die Nummer (ShopVariante).
"""
import hashlib
import json
import os
from decimal import ROUND_HALF_UP, Decimal

from django.utils import timezone

from apps.stammdaten.systeme import varianten

from .models import ShopVariante
from .shopware import BILDTYPEN

EIGENSCHAFT = "Gehäuse"
CENT = Decimal("0.01")


def variantennummer(artikel, v) -> str:
    return f"{artikel.nummer}-S" if v["schluessel"] == "S" else f"{artikel.nummer}-G{v['gehaeuse'].nummer}"


def _preis(shop, artikel, v, stufe=None):
    from .services import verkaufspreis
    netto, _ = verkaufspreis(shop, artikel, stufe)
    if netto is None:
        return None, None
    netto = netto + v["aufpreise"][int(stufe or shop.preisstufe)]  # Aufpreis derselben Preisstufe
    return netto, (netto * (1 + artikel.steuersatz.prozent / 100)).quantize(CENT, rounding=ROUND_HALF_UP)


def _option_id(shop, name) -> str:
    from .services import feste_id
    return feste_id(shop, "option", name.strip().casefold())


def senden(shop, client, artikel, parent_id, regel_ok=True) -> int:
    """Varianten eines Systems im Shop abgleichen; Rückgabe: Anzahl gesendeter oder entfernter Varianten."""
    from .services import feste_id, preisliste
    soll = varianten(artikel, shop.mandant)
    ist = {z.schluessel: z for z in ShopVariante.objects.filter(shop=shop, artikel=artikel)}
    if not soll and not ist:
        return 0
    gruppe_id = feste_id(shop, "eigenschaft", "gehaeuse")
    optionen, konfig, kinder, vermerk = {}, [], [], []
    for v in soll:
        schl, nr = v["schluessel"], variantennummer(artikel, v)
        netto, brutto = _preis(shop, artikel, v)
        if brutto is None:
            continue
        oid = _option_id(shop, v["name"])
        optionen[oid] = {"id": oid, "name": v["name"]}
        konfig.append({"id": feste_id(shop, "konfig", f"{artikel.pk}-{oid}"), "productId": parent_id, "optionId": oid})
        bestand = max(int(v["bestand"]) - shop.bestand_puffer, 0)
        kunde = None
        if regel_ok and shop.preisstufe_kunden and shop.regel_kunden_id:
            k_netto, k_brutto = _preis(shop, artikel, v, shop.preisstufe_kunden)
            if k_brutto:
                kunde = {"id": feste_id(shop, "kundenpreis", f"{artikel.pk}-{schl}"), "ruleId": shop.regel_kunden_id,
                         "quantityStart": 1, "quantityEnd": None, "price": preisliste(k_netto, k_brutto)}
        bild_von = v["gehaeuse"] or v.get("bild_artikel")  # Standard: Bild des Standardgehäuses (Meldung des Nutzers 18.12.2026)
        bild = bild_von.bilder.order_by("position", "pk").first() if bild_von is not None else None
        bild_stand = f"{bild.pk}:{bild.bild.name}"[:300] if bild else ""
        kind_id = feste_id(shop, "variante", f"{artikel.pk}-{schl}")
        stand = hashlib.sha256(json.dumps([nr, v["name"], str(netto), str(brutto), bestand, kunde and kunde["price"], parent_id, oid],
                                          sort_keys=True).encode()).hexdigest()
        z = ist.pop(schl, None)
        if z is not None and z.stand == stand and z.bild_stand == bild_stand and z.produkt_id == kind_id:
            continue
        eintrag = {"id": kind_id, "parentId": parent_id, "productNumber": nr, "options": [{"id": oid}], "stock": bestand,
                   "price": preisliste(netto, brutto)}
        if kunde:
            eintrag["prices"] = [kunde]
        if bild and (z is None or z.bild_stand != bild_stand):
            endung = os.path.splitext(bild.bild.name)[1].lstrip(".").lower()
            if endung in BILDTYPEN:
                try:
                    with bild.bild.open("rb") as datei:
                        inhalt = datei.read()
                except OSError:
                    inhalt = None
                if inhalt is not None:
                    medien_id = feste_id(shop, "medien", bild.pk)
                    client.bild_hochladen(medien_id, f"wwok-{shop.pk}-{bild.pk}", endung, inhalt)
                    bild_id = feste_id(shop, "variantenbild", f"{artikel.pk}-{schl}")
                    eintrag["media"], eintrag["coverId"] = [{"id": bild_id, "mediaId": medien_id, "position": 1}], bild_id
                else:
                    bild_stand = z.bild_stand if z else ""  # Datei fehlt: beim nächsten Lauf erneut
        kinder.append(eintrag)
        vermerk.append((schl, v, nr, kind_id, stand, bild_stand))
    # Entfallene Varianten und Optionen, deren Name sich geändert hat, entfernen
    weg = list(ist.values())
    neue_konfig = {k["id"] for k in konfig}
    alte_konfig = {feste_id(shop, "konfig", f"{artikel.pk}-{_option_id(shop, z.name)}")
                   for z in ShopVariante.objects.filter(shop=shop, artikel=artikel) if z.name} - neue_konfig
    if weg or alte_konfig:
        auftrag = {}
        if weg:
            auftrag["varianten-weg"] = {"entity": "product", "action": "delete", "payload": [{"id": z.produkt_id} for z in weg]}
        if alte_konfig:
            auftrag["konfig-weg"] = {"entity": "product_configurator_setting", "action": "delete",
                                     "payload": [{"id": i} for i in sorted(alte_konfig)]}
        client.api("POST", "/api/_action/sync", auftrag)
        ShopVariante.objects.filter(pk__in=[z.pk for z in weg]).delete()
    if kinder:
        client.api("POST", "/api/_action/sync", {
            "eigenschaft": {"entity": "property_group", "action": "upsert",
                            "payload": [{"id": gruppe_id, "name": EIGENSCHAFT, "options": list(optionen.values())}]},
            "konfig": {"entity": "product_configurator_setting", "action": "upsert", "payload": konfig}})
        client.produkte_aktualisieren(kinder)
        jetzt = timezone.now()
        for schl, v, nr, kind_id, stand, bild_stand in vermerk:
            ShopVariante.objects.update_or_create(shop=shop, artikel=artikel, schluessel=schl, defaults={
                "gehaeuse": v["gehaeuse"], "nummer": nr, "name": v["name"], "produkt_id": kind_id, "stand": stand,
                "bild_stand": bild_stand, "gesendet_am": jetzt})
    return len(kinder) + len(weg)
