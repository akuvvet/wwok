"""
Katalogartikel: Preislistenartikel (Typ P) im Shop anbieten, ohne vorher einen eigenen Artikel anzulegen.

- Die Katalogregeln des Shops wählen aus (Lieferant, Kategorie und Hersteller laut Preisliste, Ein- und Ausschluss-Stichwörter,
  Mindestbestand beim Lieferanten, EK-Spanne). Gibt es dieselbe Herstellernummer mehrmals, gilt der günstigste EK.
- Eigene Artikel gehen vor: Steht ein Artikel mit dieser Herstellernummer online, gibt es keinen Katalogartikel dazu.
- Produktnummer im Shop ist die Herstellernummer. Preis = EK + Aufschlag der Regel (mindestens EK + Mindest-Rohertrag,
  ,99-Rundung wie unter Globale Aufschläge), Bestand = Bestand beim Lieferanten.
- Bilder und Texte kommen aus Icecat; ohne Bild bleibt der Artikel draußen, wenn die Regel das verlangt.
- Fällt ein Artikel aus der Auswahl (Bestand zu klein, nicht mehr in der Preisliste, Regel aus), wird er im Shop deaktiviert.
- Eine Bestellung darauf kommt als P-Position in die Kundenbestellung; der eigene Artikel entsteht wie immer im Wareneingang.
"""
import re
import time
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.db import DatabaseError
from django.db.models import Q
from django.utils import timezone

from apps.stammdaten.models import Artikel, PreisVorgabe, Preislistenartikel, Steuersatz
from apps.stammdaten.preise import runden

from . import icecat, katalog_seo, merkmale
from .models import KatalogArtikel, KatalogSeo, SyncProtokoll
from .services import (CENT, MAX_DEAKTIVIEREN, ZEITLIMIT_TAKT, KategorieKarte, _hersteller_id, _nach_name, feste_id, preisliste)
from .shopware import ShopFehler, ShopwareClient

MAX_NUMMER = 64  # Shopware: productNumber höchstens 64 Zeichen


def katalogpreis(regel, ek, vorgabe) -> Decimal:
    """Netto-VK eines Katalogartikels."""
    vk = ek * (Decimal("100") + regel.aufschlag) / 100
    mindest = regel.mindest_rohertrag if regel.mindest_rohertrag is not None else (getattr(vorgabe, "mindest_rohertrag", None) or Decimal("0"))
    return runden(max(vk, ek + mindest), bool(vorgabe and vorgabe.rundung_99))


def brutto(netto, prozent) -> Decimal:
    return (netto * (1 + prozent / 100)).quantize(CENT, rounding=ROUND_HALF_UP)


def hersteller_schluessel(name: str) -> str:
    """Herstellername zum Vergleichen: klein, ohne Leerzeichen, Punkte, Bindestriche (G.Skill = GSKILL = g-skill)."""
    return re.sub(r"[\s.\-_]", "", (name or "").casefold())


def hersteller_namen(lieferant_id, cache=None) -> list:
    """Verschiedene Herstellernamen eines Lieferanten; mit 'cache' je Lieferant nur eine Abfrage für alle Regeln.
    order_by() ist nötig: Sonst nimmt Django die Standardsortierung (Bezeichnung) ins DISTINCT und liefert jede Preislistenzeile."""
    if cache is not None and lieferant_id in cache:
        return cache[lieferant_id]
    namen = list(Preislistenartikel.objects.filter(lieferant_id=lieferant_id).order_by().values_list("hersteller", flat=True).distinct())
    if cache is not None:
        cache[lieferant_id] = namen
    return namen


def treffer(regel, namen_cache=None):
    """Preislistenartikel, auf die die Regel zutrifft (ohne Abgleich mit anderen Regeln und eigenen Artikeln)."""
    qs = Preislistenartikel.objects.filter(lieferant=regel.lieferant, bestand__gte=regel.mindestbestand, ek__gt=0) \
        .exclude(herstellernummer="")
    if regel.kategorien_liste:
        bedingung = Q()
        for k in regel.kategorien_liste:
            bedingung |= Q(kategorie__icontains=k)
        qs = qs.filter(bedingung)
    if regel.hersteller_liste:
        gesucht = [hersteller_schluessel(h) for h in regel.hersteller_liste]
        gesucht = [g for g in gesucht if g]
        namen = hersteller_namen(regel.lieferant_id, namen_cache)
        qs = qs.filter(hersteller__in=[n for n in namen if any(hersteller_schluessel(n).startswith(g) for g in gesucht)])
    if regel.einschluss_liste:
        bedingung = Q()
        for teile in regel.einschluss_liste:
            alle = Q()
            for teil in teile:
                alle &= Q(bezeichnung__icontains=teil)
            bedingung |= alle
        qs = qs.filter(bedingung)
    for wort in regel.ausschluss_liste:
        qs = qs.exclude(bezeichnung__icontains=wort)
    if regel.ek_min is not None:
        qs = qs.filter(ek__gte=regel.ek_min)
    if regel.ek_max is not None:
        qs = qs.filter(ek__lte=regel.ek_max)
    return qs


def wirksame_regeln(shop) -> list:
    return [r for r in shop.katalogregeln.filter(aktiv=True, lieferant__gesperrt=False).select_related("kategorie", "lieferant")
            if r.kategorie.wirksam_online]


def gewuenscht(shop) -> dict:
    """Herstellernummer (klein) → (Preislistenartikel, Regel) für alles, was als Katalogartikel online sein soll."""
    eigene = set()
    for hnr in Artikel.objects.shop_sichtbar().values_list("herstellernummer", flat=True):
        if hnr.strip():
            eigene.add(hnr.strip().casefold())
    nummern = {n.strip().casefold() for n in Artikel.objects.values_list("nummer", flat=True)}  # Produktnummer darf keiner Artikelnummer gleichen
    ergebnis, namen_cache = {}, {}
    for regel in wirksame_regeln(shop):
        for e in treffer(regel, namen_cache).only("pk", "herstellernummer", "bezeichnung", "ek", "bestand", "lieferant_id", "artikel_id").iterator(chunk_size=2000):
            nummer = e.herstellernummer.strip()
            key = nummer.casefold()
            if not nummer or len(nummer) > MAX_NUMMER or "|" in nummer or key in eigene or key in nummern:  # „|“ trennt in der Shop-Suche
                continue
            bisher = ergebnis.get(key)
            if bisher is None or e.ek < bisher[0].ek:
                ergebnis[key] = (e, regel)
    return ergebnis


def regel_stand(shop) -> list:
    """Für die Shop-Seite: je Regel Treffer in der Preisliste und Katalogartikel online."""
    online = {}
    for regel_id in KatalogArtikel.objects.filter(shop=shop, im_shop_aktiv=True).values_list("regel_id", flat=True):
        online[regel_id] = online.get(regel_id, 0) + 1
    zeilen, namen_cache = [], {}
    for regel in shop.katalogregeln.select_related("kategorie", "lieferant"):
        wirksam = regel.aktiv and not regel.lieferant.gesperrt and regel.kategorie.wirksam_online
        grund = "" if wirksam else "aus" if not regel.aktiv else "Lieferant gesperrt" if regel.lieferant.gesperrt else "Kategorie offline"
        zeilen.append({"regel": regel, "treffer": treffer(regel, namen_cache).count(), "online": online.get(regel.pk, 0), "grund": grund})
    return zeilen


def _deaktivieren(shop, client, kas, ergebnis):
    vorhanden = client.produkt_ids([k.nummer for k in kas])
    payload = [{"id": k.produkt_id, "active": False} for k in kas if vorhanden.get(k.nummer) == k.produkt_id]
    if payload:
        client.produkte_aktualisieren(payload)
    KatalogArtikel.objects.filter(pk__in=[k.pk for k in kas]).update(im_shop_aktiv=False, gesendet_am=timezone.now())
    ergebnis["deaktiviert"] += len(kas)


def _merkmale(shop, e, regel, cache) -> dict:
    """Filtermerkmale eines Katalogartikels aus seiner Bezeichnung, wenn die Kategorie der Regel dazugehört."""
    if not regel.kategorie_id or regel.kategorie_id not in merkmale.bereich(shop, cache):
        return {}
    return merkmale.aus_text(e.bezeichnung or "")


def _neu_anlegen(shop, client, e, regel, lauf) -> str:
    """Einen Katalogartikel im Shop anlegen; Rückgabe: Schlüssel im Ergebnis."""
    nummer = e.herstellernummer.strip()
    produkt_id = feste_id(shop, "katalog", nummer.casefold())
    if nummer in lauf["belegt"] and lauf["belegt"][nummer] != produkt_id:
        return "belegt"  # die Nummer gehört im Shop einem fremden Produkt
    daten = None
    if not lauf["icecat_aus"]:
        try:
            daten = icecat.produktdaten(e, wartezeit=lauf["rest"]())
        except icecat.IcecatFehler as fehler:
            lauf["icecat_aus"] = True  # in diesem Lauf nicht weiter fragen
            lauf["ergebnis"]["fehler"].append(str(fehler))
    if regel.nur_mit_bild and not (daten and daten.bilder):
        return "ohne_bild"
    netto = katalogpreis(regel, e.ek, lauf["vorgabe"])
    eintrag = {
        "id": produkt_id, "productNumber": nummer, "name": ((daten.titel if daten else "") or e.bezeichnung)[:255],
        "description": (daten.beschreibung if daten else "") or "", "manufacturerNumber": nummer,
        "taxId": lauf["steuer_id"], "stock": int(e.bestand or 0), "active": True, "isCloseout": True,
        "price": preisliste(netto, brutto(netto, lauf["steuer"])),
        "visibilities": [{"id": feste_id(shop, "sichtbar-katalog", nummer.casefold()), "salesChannelId": lauf["kanal"], "visibility": 30}]}
    eintrag = {k: v for k, v in eintrag.items() if v not in ("", None)}
    seo = lauf["seo"].get(nummer.casefold())
    if seo is not None:  # SEO-Texte aus dem Import (katalog_seo.py)
        eintrag.update(katalog_seo.shopfelder(seo, (daten.beschreibung if daten else "") or ""))
    if e.ean.strip():
        eintrag["ean"] = e.ean.strip()
    if e.hersteller.strip():
        eintrag["manufacturerId"] = _hersteller_id(shop, client, lauf["hersteller"], e.hersteller.strip())
    kategorie_id = lauf["kategorien"].id_fuer(regel.kategorie)
    if kategorie_id:
        eintrag["categories"] = [{"id": kategorie_id}]
    if regel.lieferzeit_id.strip():
        eintrag["deliveryTimeId"] = regel.lieferzeit_id.strip()
    if e.gewicht_kg is not None:
        eintrag["weight"] = float(e.gewicht_kg)
    for feld, wert in (("length", e.laenge_cm), ("width", e.breite_cm), ("height", e.hoehe_cm)):
        if wert is not None:
            eintrag[feld] = float(wert * 10)
    medien = []
    for stelle, adresse in enumerate(daten.bilder if daten else []):
        if medien and lauf["rest"]() <= 1:  # Zeit um: mit den Bildern, die schon da sind
            break
        try:
            endung, inhalt = icecat.bild_laden(adresse, wartezeit=lauf["rest"]())
        except icecat.IcecatFehler:
            continue  # ein fehlendes Bild hält den Artikel nicht auf, solange eines da ist
        medien_id = feste_id(shop, "katalog-medien", f"{nummer.casefold()}/{stelle}")
        client.bild_hochladen(medien_id, f"wwok-k{shop.pk}-{produkt_id[:12]}-{stelle}", endung, inhalt)
        medien.append({"id": feste_id(shop, "katalog-bild", f"{nummer.casefold()}/{stelle}"), "mediaId": medien_id, "position": stelle})
    if regel.nur_mit_bild and not medien:
        return "ohne_bild"
    if medien:
        eintrag["media"], eintrag["coverId"] = medien, medien[0]["id"]
    werte = _merkmale(shop, e, regel, lauf)
    merkmal_ids = merkmale.option_ids(shop, werte)
    if merkmal_ids:
        merkmale.gruppen_senden(shop, client, werte, lauf)
        eintrag["properties"] = [{"id": i} for i in merkmal_ids]
    # Erst merken, dann senden: Scheitert das Senden, findet der nächste Lauf das Produkt nicht im Shop und legt es neu an;
    # gelingt es, ist es nie ein Produkt ohne Zuordnung, das WaWOK nicht mehr abschalten könnte
    KatalogArtikel.objects.update_or_create(shop=shop, nummer=nummer, defaults={
        "preislistenartikel": e, "regel": regel, "produkt_id": produkt_id, "gemeldeter_bestand": eintrag["stock"],
        "gemeldeter_preis": brutto(netto, lauf["steuer"]), "im_shop_aktiv": True, "gesendet_am": timezone.now(),
        "merkmal_ids": merkmal_ids})
    client.produkte_aktualisieren([eintrag])
    if seo is not None:
        KatalogSeo.objects.filter(pk=seo.pk).update(gesendet_am=timezone.now())
    return "neu"


def katalog_abgleichen(shop, client=None, alle=False, zeitlimit=ZEITLIMIT_TAKT) -> dict:
    """Katalogartikel abgleichen: Entfallene deaktivieren, Bestand und Preis nachziehen, neue anlegen (bis zum Zeitlimit;
    der nächste Lauf macht weiter). Ohne 'alle' gehen nur Änderungen hinaus, und es wird nie mehr als die Hälfte
    (ab MAX_DEAKTIVIEREN Stück) auf einmal abgeschaltet: ein kaputter Preislistenimport soll nicht den Katalog leeren."""
    client = client or ShopwareClient(shop)
    client.wartezeit = min(zeitlimit, client.wartezeit)
    ende = time.monotonic() + zeitlimit
    shop.letzter_katalogabgleich = timezone.now()
    shop.save(update_fields=["letzter_katalogabgleich"])
    ergebnis = {"neu": 0, "aktualisiert": 0, "unveraendert": 0, "deaktiviert": 0, "ohne_bild": 0, "belegt": 0, "offen": 0,
                "fehler": [], "kategorie_fehlt": set(), "kategorie_neu": [], "kategorie_geaendert": []}
    try:
        soll = gewuenscht(shop)
        vorhandene = {k.nummer.casefold(): k for k in KatalogArtikel.objects.filter(shop=shop).select_related("preislistenartikel")}
        # 1. Entfallene abschalten
        weg = [k for key, k in vorhandene.items() if k.im_shop_aktiv and key not in soll]
        aktiv = sum(1 for k in vorhandene.values() if k.im_shop_aktiv)
        if weg and len(weg) > MAX_DEAKTIVIEREN and len(weg) * 2 > aktiv and not alle:
            ergebnis["fehler"].append(f"{len(weg)} von {aktiv} Katalogartikeln wären abzuschalten, das ist ungewöhnlich viel. Nichts abgeschaltet; "
                                      "stimmt es, „Katalog senden“ mit „alle“ auslösen")
        elif weg:
            _deaktivieren(shop, client, weg, ergebnis)
        # 2. Vorhandene nachziehen
        steuersatz = Steuersatz.standard()
        if steuersatz is None:
            raise ShopFehler("Es ist kein Steuersatz angelegt.")
        vorgabe = PreisVorgabe.objects.first()
        bekannt = [(key, vorhandene[key]) for key in soll if key in vorhandene]
        im_shop = client.produkt_ids([k.nummer for _, k in bekannt]) if bekannt else {}
        payload, gemerkt, merkmal_cache, merkmal_weg = [], [], {}, []
        seo_karte, seo_gesendet = katalog_seo.seo_karte(shop), []
        for key, k in bekannt:
            e, regel = soll[key]
            if im_shop.get(k.nummer) != k.produkt_id:  # im Shop gelöscht: neu anlegen
                k.delete()
                del vorhandene[key]
                continue
            netto = katalogpreis(regel, e.ek, vorgabe)
            preis, bestand_neu = brutto(netto, steuersatz.prozent), int(e.bestand or 0)
            werte = _merkmale(shop, e, regel, merkmal_cache)
            merkmal_ids = merkmale.option_ids(shop, werte)
            merkmale_neu = set(merkmal_ids) != set(k.merkmal_ids or [])
            seo = seo_karte.get(key)
            seo_senden = seo is not None and (alle or seo.offen)
            if not (alle or not k.im_shop_aktiv or k.gemeldeter_preis != preis or k.gemeldeter_bestand != bestand_neu
                    or k.preislistenartikel_id != e.pk or k.regel_id != regel.pk or merkmale_neu or seo_senden):
                ergebnis["unveraendert"] += 1
                continue
            eintrag = {"id": k.produkt_id, "active": True, "stock": bestand_neu, "price": preisliste(netto, preis)}
            if seo_senden:
                eintrag.update(katalog_seo.shopfelder(seo, katalog_seo.icecat_beschreibung(e)))
                seo_gesendet.append(seo.pk)
            if merkmal_ids:
                merkmale.gruppen_senden(shop, client, werte, merkmal_cache)
                eintrag["properties"] = [{"id": i} for i in merkmal_ids]
            payload.append(eintrag)
            merkmal_weg.append((k.produkt_id, list(k.merkmal_ids or []), merkmal_ids))
            k.merkmal_ids = merkmal_ids
            k.preislistenartikel_id, k.regel, k.gemeldeter_preis, k.gemeldeter_bestand, k.im_shop_aktiv = e.pk, regel, preis, bestand_neu, True
            gemerkt.append(k)
        if payload:
            client.produkte_aktualisieren(payload)
            for produkt_id, alt, neu in merkmal_weg:
                merkmale.entfernen(client, produkt_id, alt, neu)
            jetzt = timezone.now()
            for k in gemerkt:
                k.gesendet_am = jetzt
            if seo_gesendet:
                KatalogSeo.objects.filter(pk__in=seo_gesendet).update(gesendet_am=jetzt)
            noch_da = set(Preislistenartikel.objects.filter(pk__in=[k.preislistenartikel_id for k in gemerkt]).values_list("pk", flat=True))
            for k in gemerkt:  # während des Laufs aus der Preisliste entfernt: Verweis lösen, der nächste Lauf schaltet ab
                if k.preislistenartikel_id not in noch_da:
                    k.preislistenartikel_id = None
            KatalogArtikel.objects.bulk_update(gemerkt, ["preislistenartikel", "regel", "gemeldeter_preis", "gemeldeter_bestand", "im_shop_aktiv", "gesendet_am",
                                                     "merkmal_ids"])
            ergebnis["aktualisiert"] += len(gemerkt)
        # 3. Neue anlegen, bis die Zeit um ist
        neue = sorted((soll[key] for key in soll if key not in vorhandene), key=lambda t: (t[1].name, t[0].herstellernummer))
        if neue and time.monotonic() >= ende:
            ergebnis["offen"] += len(neue)
        elif neue:
            steuer_id = {Decimal(str(s["taxRate"])).normalize(): s["id"] for s in client.steuern()}.get(steuersatz.prozent.normalize())
            if not steuer_id:
                raise ShopFehler(f"Steuersatz {steuersatz.prozent} % fehlt im Shop.")
            lauf = {"vorgabe": vorgabe, "steuer": steuersatz.prozent, "steuer_id": steuer_id, "kanal": client.verkaufskanal(),
                    "hersteller": _nach_name(client.hersteller()), "kategorien": KategorieKarte(shop, client, ergebnis),
                    "seo": seo_karte, "belegt": client.produkt_ids([e.herstellernummer.strip() for e, _ in neue]), "icecat_aus": False, "ergebnis": ergebnis,
                    "rest": lambda: max(1, min(icecat.WARTEZEIT, int(ende - time.monotonic())))}
            neue_eintraege = Preislistenartikel.objects.in_bulk([e.pk for e, _ in neue])  # alle Felder (Bezeichnung, EAN, Maße)
            for stelle, (e, regel) in enumerate(neue):
                if time.monotonic() > ende:
                    ergebnis["offen"] += len(neue) - stelle
                    break
                eintrag = neue_eintraege.get(e.pk)
                if eintrag is None:  # inzwischen aus der Preisliste entfernt
                    continue
                try:
                    ergebnis[_neu_anlegen(shop, client, eintrag, regel, lauf)] += 1
                except (ShopFehler, DatabaseError) as fehler:  # DatabaseError: Eintrag während des Laufs entfernt
                    ergebnis["fehler"].append(f"{e.herstellernummer}: {fehler}")
                    if len(ergebnis["fehler"]) >= 20:  # der Shop hakt: Rest im nächsten Lauf
                        ergebnis["offen"] += len(neue) - stelle - 1
                        break
    except ShopFehler as fehler:
        SyncProtokoll.objects.create(shop=shop, art="katalog", erfolgreich=False, meldung=str(fehler)[:500])
        raise
    if ergebnis["offen"] and shop.katalog_takt:  # nächster Zeitplan-Aufruf macht gleich weiter
        shop.letzter_katalogabgleich = timezone.now() - timedelta(minutes=shop.katalog_takt)
        shop.save(update_fields=["letzter_katalogabgleich"])
    SyncProtokoll.objects.create(shop=shop, art="katalog", erfolgreich=not ergebnis["fehler"], meldung=katalog_meldung(ergebnis)[:500])
    return ergebnis


def katalog_meldung(e: dict) -> str:
    teile = [f"Katalog: {e['neu']} neu, {e['aktualisiert']} aktualisiert, {e['unveraendert']} unverändert, {e['deaktiviert']} abgeschaltet"]
    if e["ohne_bild"]:
        teile.append(f"{e['ohne_bild']} ohne Bild nicht angelegt")
    if e["belegt"]:
        teile.append(f"{e['belegt']} nicht angelegt, weil die Nummer im Shop schon einem anderen Produkt gehört")
    if e["offen"]:
        teile.append(f"{e['offen']} noch offen, nächster Lauf macht weiter")
    if e["fehler"]:
        teile.append(f"{len(e['fehler'])} Probleme: " + "; ".join(e["fehler"][:3]))
    return ", ".join(teile)


def katalog_faellig(shop, jetzt=None) -> bool:
    if not shop.katalog_takt or not shop.katalogregeln.exists():
        return False
    jetzt = jetzt or timezone.now()
    return not shop.letzter_katalogabgleich or jetzt - shop.letzter_katalogabgleich >= timedelta(minutes=shop.katalog_takt)


def katalogartikel_fuer(shop, nummer: str):
    """Preislistenartikel hinter einer Produktnummer aus dem Shop, oder None."""
    if not nummer:
        return None
    k = KatalogArtikel.objects.filter(shop=shop, nummer__iexact=nummer.strip()).select_related("preislistenartikel__artikel").first()
    return k.preislistenartikel if k else None
