"""Kurzbeschreibung, Metatitel, Keywords und Meta-Description der Kategorien aus einer JSON-Datei übernehmen
(Wunsch des Nutzers 18.12.2026: Texte aus dem Sortiment des Shops). Zuordnung über die Kategorienummer, sonst über den
Namen (eindeutig, Groß/klein egal). Standard: nur leere Felder füllen. Ins Shop gehen die Texte danach mit dem nächsten
Abgleich bzw. „Artikeldaten senden“ (shop.services.kategorie_texte_senden).

    python manage.py kategorie_texte_laden                 # Datei apps/stammdaten/daten/kategorie_texte.json
    python manage.py kategorie_texte_laden --probe         # nur anzeigen, nichts speichern
    python manage.py kategorie_texte_laden --ueberschreiben
"""
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.stammdaten.models import Kategorie

STANDARD = Path(__file__).resolve().parents[2] / "daten" / "kategorie_texte.json"
FELDER = ("kurzbeschreibung", "meta_titel", "keywords", "meta_description")


def finden(eintrag, nach_name):
    nummer = str(eintrag.get("nummer") or "").strip()
    if nummer:
        k = Kategorie.objects.filter(nummer=nummer).first()
        if k is not None:
            return k
    for name in eintrag.get("namen", []):
        treffer = nach_name.get(name.strip().casefold(), [])
        if len(treffer) == 1:
            return treffer[0]
    return None


def laden(daten, ueberschreiben=False) -> dict:
    """Übernimmt die Texte; Rückgabe: {"geaendert": [...], "unveraendert": [...], "nicht_gefunden": [...]}."""
    nach_name = {}
    for k in Kategorie.objects.all():
        nach_name.setdefault(k.name.strip().casefold(), []).append(k)
    ergebnis = {"geaendert": [], "unveraendert": [], "nicht_gefunden": []}
    for eintrag in daten.get("kategorien", []):
        k = finden(eintrag, nach_name)
        if k is None:
            ergebnis["nicht_gefunden"].append(eintrag.get("nummer") or " / ".join(eintrag.get("namen", [])))
            continue
        neu = {f: (eintrag.get(f) or "").strip() for f in FELDER}
        aenderung = {f: w for f, w in neu.items() if w and (ueberschreiben or not (getattr(k, f) or "").strip()) and getattr(k, f) != w}
        if aenderung:
            for feld, wert in aenderung.items():
                setattr(k, feld, wert)
            k.save(update_fields=list(aenderung))
            ergebnis["geaendert"].append(k)
        else:
            ergebnis["unveraendert"].append(k)
    return ergebnis


class Command(BaseCommand):
    help = "Kategorietexte (Kurzbeschreibung, Metatitel, Keywords, Meta-Description) aus JSON übernehmen; nur leere Felder, außer --ueberschreiben."

    def add_arguments(self, parser):
        parser.add_argument("--datei", default=str(STANDARD))
        parser.add_argument("--ueberschreiben", action="store_true", help="auch vorhandene Texte ersetzen")
        parser.add_argument("--probe", action="store_true", help="nur anzeigen, nichts speichern")

    def handle(self, datei, ueberschreiben, probe, **opts):
        try:
            daten = json.loads(Path(datei).read_text(encoding="utf-8"))
        except (OSError, ValueError) as fehler:
            raise CommandError(f"Datei nicht lesbar: {fehler}")
        with transaction.atomic():
            ergebnis = laden(daten, ueberschreiben)
            if probe:
                transaction.set_rollback(True)
        vorsilbe = "Würde ändern" if probe else "Geändert"
        self.stdout.write(f"{vorsilbe}: {len(ergebnis['geaendert'])} Kategorie(n)")
        for k in ergebnis["geaendert"]:
            self.stdout.write(f"  {k.nummer or '-'}  {k}")
        self.stdout.write(f"Unverändert (schon Text vorhanden oder gleich): {len(ergebnis['unveraendert'])}")
        if ergebnis["nicht_gefunden"]:
            self.stdout.write(f"Nicht gefunden: {len(ergebnis['nicht_gefunden'])} – " + ", ".join(ergebnis["nicht_gefunden"]))
        if not probe and ergebnis["geaendert"]:
            self.stdout.write("Die Texte gehen mit dem nächsten Shop-Abgleich bzw. „Artikeldaten senden“ in den Shop.")
