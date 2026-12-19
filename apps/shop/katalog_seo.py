"""SEO-Texte für Katalogartikel (Lieferantenartikel im Shop, Wunsch des Nutzers 19.12.2026).

- Export: Excel mit allen im Shop aktiven Katalogartikeln eines Shops, Angaben aus Preisliste und Icecat und den SEO-Spalten
  (vorhandene Werte vorausgefüllt). Die Datei geht ausgefüllt zurück in den Import.
- Import: erst Vorschau, dann übernehmen. Geändert werden nur SEO-Texte (Metatitel, Meta-Description, Meta-Keywords,
  Suchbegriffe, Kurzbeschreibung) je Shop und Produktnummer; leere Zellen lassen den alten Wert stehen. Nummern, die im Shop
  kein Katalogartikel sind, werden gemeldet und übersprungen.
- Senden: Der Katalogabgleich schickt geänderte Texte mit (siehe katalog.py).
- Wareneingang: Wird aus dem Katalogartikel ein eigener Artikel, übernimmt dieser leere SEO-Felder von hier.
"""
import io
import re

from django.db import transaction
from django.utils import timezone
from django.utils.html import linebreaks

from apps.stammdaten.leistung_import import ImportFehler, datei_lesen, kopfname, text

from . import icecat
from .models import KatalogArtikel, KatalogSeo, Produktdaten

SEO_FELDER = ("meta_titel", "meta_description", "meta_keywords", "keywords", "kurzbeschreibung")
NAMEN = {"meta_titel": "Metatitel", "meta_description": "Meta-Description", "meta_keywords": "Meta-Keywords",
         "keywords": "Suchbegriffe", "kurzbeschreibung": "Kurzbeschreibung"}
SPALTEN = {
    "nummer": ("produktnummer", "produktnummerimshop", "herstellernummer", "herstnr", "artikelnummer", "artikel", "nummer"),
    "meta_titel": ("metatitel", "metatitle"),
    "meta_description": ("metadescription", "metabeschreibung"),
    "meta_keywords": ("metakeywords",),
    "keywords": ("suchbegriffe", "keywords"),
    "kurzbeschreibung": ("kurzbeschreibung",),
    "hinweis": ("hinweis",),
}
EXPORT_KOPF = ["Produktnummer", "Hersteller", "Bezeichnung (Preisliste)", "Titel im Shop (Icecat)", "EAN", "Lieferant",
               "Kategorie beim Lieferanten", "Kategorie im Shop", "Katalogregel", "Preis brutto", "Metatitel", "Meta-Description",
               "Meta-Keywords", "Suchbegriffe", "Kurzbeschreibung"]


def seo_karte(shop) -> dict:
    """Produktnummer (klein) → KatalogSeo des Shops."""
    return {s.nummer.casefold(): s for s in KatalogSeo.objects.filter(shop=shop)}


# ---- Export ---------------------------------------------------------------------------------------------------------

def exportieren(shop) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font

    wb = Workbook()
    ws = wb.active
    ws.title = "Katalogartikel"
    ws.append(EXPORT_KOPF)
    for zelle in ws[1]:
        zelle.font = Font(bold=True)
    seo = seo_karte(shop)
    kas = list(KatalogArtikel.objects.filter(shop=shop, im_shop_aktiv=True)
               .select_related("preislistenartikel__lieferant", "regel__kategorie").order_by("nummer"))
    schluessel = {icecat.schluessel(k.preislistenartikel.hersteller, k.preislistenartikel.herstellernummer)
                  for k in kas if k.preislistenartikel_id}
    titel = dict(Produktdaten.objects.filter(schluessel__in=schluessel).values_list("schluessel", "titel"))
    for k in kas:
        e, r, s = k.preislistenartikel, k.regel, seo.get(k.nummer.casefold())
        ws.append([
            k.nummer, e.hersteller if e else "", e.bezeichnung if e else "",
            titel.get(icecat.schluessel(e.hersteller, e.herstellernummer), "") if e else "", e.ean if e else "",
            (e.lieferant.kurzname or e.lieferant.name1) if e else "", e.kategorie if e else "",
            r.kategorie.name if r and r.kategorie_id else "", r.name if r else "",
            k.gemeldeter_preis, *[getattr(s, f) if s else "" for f in SEO_FELDER]])
    ws.freeze_panes = "B2"
    for spalte, breite in zip("ABCDEFGHIJKLMNO", (22, 16, 50, 50, 16, 14, 30, 22, 22, 12, 50, 60, 40, 40, 60)):
        ws.column_dimensions[spalte].width = breite
    for zeile in ws.iter_rows(min_row=2, min_col=10, max_col=10):
        for zelle in zeile:
            zelle.number_format = "#,##0.00"
            zelle.alignment = Alignment(horizontal="right")
    puffer = io.BytesIO()
    wb.save(puffer)
    return puffer.getvalue()


# ---- Import ---------------------------------------------------------------------------------------------------------

def spalten_finden(kopf) -> dict:
    namen = [kopfname(k) for k in kopf]
    spalten = {feld: next((namen.index(n) for n in moegliche if n in namen), None) for feld, moegliche in SPALTEN.items()}
    if spalten["nummer"] is None:
        raise ImportFehler("In der Kopfzeile fehlt die Produktnummer (Spalte „Produktnummer“).")
    if not any(spalten[f] is not None for f in SEO_FELDER):
        raise ImportFehler("Keine SEO-Spalte erkannt (Metatitel, Meta-Description, Meta-Keywords, Suchbegriffe, Kurzbeschreibung).")
    return {f: i for f, i in spalten.items() if i is not None}


def planen(shop, dateiname: str, inhalt: bytes) -> dict:
    """Liest die Datei und vergleicht mit den gespeicherten SEO-Texten des Shops, ohne etwas zu speichern."""
    zeilen = datei_lesen(dateiname, inhalt)
    if not zeilen:
        raise ImportFehler("Die Datei ist leer.")
    spalten = spalten_finden(zeilen[0])
    felder = [f for f in SEO_FELDER if f in spalten]
    katalog = {n.casefold(): n for n in KatalogArtikel.objects.filter(shop=shop).values_list("nummer", flat=True)}
    seo = seo_karte(shop)
    plan = {"aenderungen": [], "unveraendert": 0, "fehler": [], "hinweise": [], "felder": [NAMEN[f] for f in felder]}
    gesehen = set()
    for nr, zeile in enumerate(zeilen[1:], start=2):
        if not any(text(w) for w in zeile):
            continue

        def zelle(feld):
            i = spalten.get(feld)
            return text(zeile[i]).strip() if i is not None and i < len(zeile) else ""

        nummer = zelle("nummer")
        if not nummer:
            plan["fehler"].append(f"Zeile {nr}: Die Produktnummer fehlt.")
            continue
        key = nummer.casefold()
        if key in gesehen:
            plan["fehler"].append(f"Zeile {nr}: Produktnummer {nummer} steht doppelt in der Datei.")
            continue
        gesehen.add(key)
        if key not in katalog:
            plan["fehler"].append(f"Zeile {nr}: {nummer} ist in diesem Shop kein Katalogartikel.")
            continue
        if zelle("hinweis"):
            plan["hinweise"].append(f"{katalog[key]}: {zelle('hinweis')}")
        bisher = seo.get(key)
        neu = {}
        for feld in felder:
            wert = zelle(feld)
            if wert and wert != (getattr(bisher, feld) if bisher else ""):
                neu[feld] = wert
        if neu:
            plan["aenderungen"].append({"nummer": katalog[key], "neu": neu,
                                        "liste": [(NAMEN[f], getattr(bisher, f) if bisher else "", w) for f, w in neu.items()]})
        else:
            plan["unveraendert"] += 1
    return plan


@transaction.atomic
def ausfuehren(shop, plan) -> int:
    """Schreibt die geplanten Änderungen; gibt die Anzahl geänderter Katalogartikel zurück."""
    jetzt = timezone.now()
    for eintrag in plan["aenderungen"]:
        seo = KatalogSeo.objects.select_for_update().filter(shop=shop, nummer__iexact=eintrag["nummer"]).first() \
            or KatalogSeo(shop=shop, nummer=eintrag["nummer"])
        for feld, wert in eintrag["neu"].items():
            setattr(seo, feld, wert)
        seo.geaendert_am = jetzt
        seo.save()
    return len(plan["aenderungen"])


# ---- Senden ---------------------------------------------------------------------------------------------------------

def _html(wert: str) -> str:
    wert = (wert or "").strip()
    return wert if re.search(r"<[a-zA-Z]", wert) else linebreaks(wert, autoescape=True) if wert else ""


def shopfelder(seo, icecat_beschreibung: str = "") -> dict:
    """Felder fürs Produkt in Shopware. Kurzbeschreibung steht über der Beschreibung aus Icecat. Leere Felder fehlen."""
    werte = {"metaTitle": seo.meta_titel.strip()[:255], "metaDescription": seo.meta_description.strip()[:255],
             "keywords": seo.meta_keywords.strip()[:255],
             "customSearchKeywords": [w.strip() for w in re.split(r"[,;\n]", seo.keywords) if w.strip()]}
    if seo.kurzbeschreibung.strip():
        werte["description"] = "\n\n".join(t for t in (_html(seo.kurzbeschreibung), (icecat_beschreibung or "").strip()) if t)
    return {k: v for k, v in werte.items() if v not in ("", [])}


def icecat_beschreibung(eintrag) -> str:
    """Bereits gespeicherte Beschreibung aus Icecat (ohne neue Abfrage)."""
    if eintrag is None:
        return ""
    daten = Produktdaten.objects.filter(schluessel=icecat.schluessel(eintrag.hersteller, eintrag.herstellernummer)).first()
    return daten.beschreibung if daten else ""


# ---- Wareneingang ---------------------------------------------------------------------------------------------------

def auf_artikel_uebertragen(artikel, herstellernummer: str, speichern: bool = True) -> bool:
    """Leere SEO-Felder des neuen eigenen Artikels aus den SEO-Texten des Katalogartikels füllen (erster Shop mit Texten).
    Ohne 'speichern' nur am (ungespeicherten) Objekt setzen, z. B. als Vorbelegung der Artikelmaske."""
    nummer = (herstellernummer or "").strip()
    if not nummer:
        return False
    seo = KatalogSeo.objects.filter(nummer__iexact=nummer).order_by("shop_id").first()
    if seo is None:
        return False
    geaendert = [f for f in SEO_FELDER if not (getattr(artikel, f) or "").strip() and getattr(seo, f).strip()]
    for f in geaendert:
        setattr(artikel, f, getattr(seo, f))
    if geaendert and speichern:
        artikel.save(update_fields=geaendert)
    return bool(geaendert)
