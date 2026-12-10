"""SEO-Import (Wunsch des Nutzers 10.12.2026): Datei „SEO-Metadaten …“ (CSV/Excel) unverändert einlesen, erst Vorschau, dann
übernehmen. Geändert werden nur die SEO-Felder vorhandener Artikel (Typ A und G); unbekannte Nummern und Leistungen werden nur
gemeldet. Auf Wunsch wird der „SEO-Produktname“ zur Bezeichnung. Leere Zellen lassen den vorhandenen Wert stehen."""
from django.db import transaction

from .leistung_import import ImportFehler, datei_lesen, kopfname, text
from .models import Artikel

SPALTEN = {
    "nummer": ("artikel", "artikelnummer", "artikelnr", "nummer", "nr", "artnr"),
    "bezeichnung": ("seoproduktname", "produktname"),
    "meta_titel": ("metatitel", "metatitle"),
    "meta_description": ("metadescription", "metabeschreibung"),
    "meta_keywords": ("metakeywords",),
    "keywords": ("suchbegriffe", "keywords"),
    "kurzbeschreibung": ("kurzbeschreibung",),
    "hinweis": ("hinweis",),
}
SEO_FELDER = ("meta_titel", "meta_description", "meta_keywords", "keywords", "kurzbeschreibung")
NAMEN = {"bezeichnung": "Bezeichnung", "meta_titel": "Metatitel", "meta_description": "Meta-Description",
         "meta_keywords": "Meta-Keywords", "keywords": "Suchbegriffe", "kurzbeschreibung": "Kurzbeschreibung"}
MAX_BEZEICHNUNG = Artikel._meta.get_field("bezeichnung").max_length


def spalten_finden(kopf) -> dict:
    namen = [kopfname(k) for k in kopf]
    spalten = {feld: next((namen.index(n) for n in moegliche if n in namen), None) for feld, moegliche in SPALTEN.items()}
    if spalten["nummer"] is None:
        raise ImportFehler("In der Kopfzeile fehlt die Artikelnummer (Spalte „Artikel“ oder „Artikelnummer“).")
    if not any(spalten[f] is not None for f in SEO_FELDER):
        raise ImportFehler("Keine SEO-Spalte erkannt (Meta-Titel, Meta-Description, Meta-Keywords, Suchbegriffe, Kurzbeschreibung).")
    return {f: i for f, i in spalten.items() if i is not None}


def planen(dateiname: str, inhalt: bytes, bezeichnung: bool = False) -> dict:
    """Liest die Datei und vergleicht mit den Artikeln, ohne etwas zu speichern. bezeichnung: SEO-Produktname übernehmen."""
    zeilen = datei_lesen(dateiname, inhalt)
    if not zeilen:
        raise ImportFehler("Die Datei ist leer.")
    spalten = spalten_finden(zeilen[0])
    felder = [f for f in (("bezeichnung",) if bezeichnung else ()) + SEO_FELDER if f in spalten]
    plan = {"aenderungen": [], "unveraendert": 0, "fehler": [], "hinweise": [], "felder": [NAMEN[f] for f in felder],
            "bezeichnung_moeglich": "bezeichnung" in spalten}
    gesehen = set()
    for nr, zeile in enumerate(zeilen[1:], start=2):
        if not any(text(w) for w in zeile):
            continue

        def zelle(feld):
            i = spalten.get(feld)
            return text(zeile[i]).strip() if i is not None and i < len(zeile) else ""

        nummer = zelle("nummer")
        if not nummer:
            plan["fehler"].append(f"Zeile {nr}: Die Artikelnummer fehlt.")
            continue
        if nummer.lower() in gesehen:
            plan["fehler"].append(f"Zeile {nr}: Artikel {nummer} steht doppelt in der Datei.")
            continue
        gesehen.add(nummer.lower())
        artikel = Artikel.objects.filter(nummer__iexact=nummer).first()
        if artikel is None:
            plan["fehler"].append(f"Zeile {nr}: Artikel {nummer} gibt es nicht.")
            continue
        if artikel.typ == "L":
            plan["fehler"].append(f"Zeile {nr}: {nummer} ist eine Leistung (nicht im Shop) und wird übersprungen.")
            continue
        if zelle("hinweis"):
            plan["hinweise"].append(f"{artikel.nummer}: {zelle('hinweis')}")
        neu = {}
        for feld in felder:
            wert = zelle(feld)
            if feld == "bezeichnung":
                wert = " ".join(wert.split())[:MAX_BEZEICHNUNG]
            if wert and wert != getattr(artikel, feld):
                neu[feld] = wert
        if neu:
            plan["aenderungen"].append({"artikel": artikel, "neu": neu,
                                        "liste": [(NAMEN[f], getattr(artikel, f), w) for f, w in neu.items()]})
        else:
            plan["unveraendert"] += 1
    return plan


@transaction.atomic
def ausfuehren(plan) -> int:
    """Schreibt die geplanten Änderungen; gibt die Anzahl geänderter Artikel zurück."""
    for eintrag in plan["aenderungen"]:
        artikel = Artikel.objects.select_for_update().get(pk=eintrag["artikel"].pk)
        for feld, wert in eintrag["neu"].items():
            setattr(artikel, feld, wert)
        artikel.save(update_fields=list(eintrag["neu"]))
    return len(plan["aenderungen"])
