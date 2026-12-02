"""Preise neu aufstellen (Entscheidung des Nutzers 02.12.2026): EK aus der Lieferanten-Preisliste, VK per Aufschlag.

Anlass: Beim Mention-Import kamen alte EKs (als „manuell“) und alte VKs als feste Preise herein; sie folgen weder der
Preisliste noch dem Aufschlag und sind oft zu hoch. Der Befehl
  1. übernimmt den günstigsten Lieferanten-EK je Herstellernummer (wie Einkauf → Preislisten → „Günstigsten EK in Artikel
     übernehmen“),
  2. stellt jeden festen VK1–VK3 auf „Aufschlag fix“ um: VK = EK × (100 + Aufschlag) / 100, Aufschlag vom Artikel, sonst von
     der Kategorie, sonst global (Verwaltung → Globale Aufschläge).
Ein fester VK bleibt stehen, wenn sich ohne ihn kein Preis ergäbe (kein EK oder kein Aufschlag). Leistungen (Typ L) bleiben
immer fest, Gruppen (Typ G) nur mit --mit-gruppen: ihr EK ist die Summe der Komponenten (Leistungen mit 0 €), ein Aufschlag
darauf liegt oft weit unter dem bisherigen Gruppenpreis.

Ohne --ausfuehren ist es nur eine Vorschau: es wird alles gerechnet und wieder verworfen. Die CSV zeigt je Artikel alt und neu."""
import csv
from decimal import Decimal

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q

from apps.stammdaten.models import Artikel, ArtikelMandant, Artikeltyp, _ek_quelle
from apps.stammdaten.preise import stufenpreis

STUFEN = (1, 2, 3)
AUS_PREISLISTE = ("Preisimport", "Summe der Komponenten")  # dazu jede Quelle „Preisliste …“

KOPF = ["Nummer", "Herstellernummer", "Bezeichnung", "EK vorher", "EK neu", "EK-Quelle",
        "VK1 alt", "VK1 neu", "VK2 alt", "VK2 neu", "VK3 alt", "VK3 neu", "VK1 Änderung"]


class Vorschau(Exception):
    """Bricht die Transaktion der Vorschau ab."""


def _feste(mit_gruppen=False):
    return (Artikel.objects.exclude(typ__in=[Artikeltyp.L] if mit_gruppen else [Artikeltyp.L, Artikeltyp.G])
            .filter(Q(vk1__isnull=False) | Q(vk2__isnull=False) | Q(vk3__isnull=False)))


def umstellen(nur_preisliste=False, ek_uebernehmen=True, mit_gruppen=False):
    """Rechnet die Umstellung und schreibt sie; Commit oder Rollback entscheidet der Aufrufer. Gibt (Zeilen, Zahlen) zurück."""
    zahlen = {"ek_neu": 0, "artikel": 0, "stufen": 0, "bleibt_ohne_ek": 0, "bleibt_nicht_preisliste": 0}
    ek_vorher = {a.pk: _ek_quelle(a, mit_kosten=False)[0] for a in _feste(mit_gruppen).iterator(chunk_size=500)}
    if ek_uebernehmen:
        from apps.einkauf.bestpreis import bestpreise
        zahlen["ek_neu"] = len(bestpreise(anwenden=True)["aenderungen"])
    zeilen, geaendert, mandant_aus = [], [], {s: [] for s in STUFEN}
    for a in _feste(mit_gruppen).select_related("kategorie").order_by("nummer").iterator(chunk_size=500):
        ek, quelle = _ek_quelle(a, mit_kosten=False)
        if nur_preisliste and not (quelle.startswith("Preisliste") or quelle in AUS_PREISLISTE):
            zahlen["bleibt_nicht_preisliste"] += 1
            continue
        alt = {s: getattr(a, f"vk{s}") for s in STUFEN}
        neu = dict(alt)
        for s in STUFEN:
            if alt[s] is None:
                continue
            setattr(a, f"vk{s}", None)
            preis = stufenpreis(a, s)
            if preis is None:  # ohne EK oder Aufschlag gäbe es keinen Preis: der feste VK bleibt
                setattr(a, f"vk{s}", alt[s])
            else:
                neu[s] = preis
                mandant_aus[s].append(a.pk)
                zahlen["stufen"] += 1
        if all(getattr(a, f"vk{s}") == alt[s] for s in STUFEN):
            zahlen["bleibt_ohne_ek"] += 1
            continue
        geaendert.append(a)
        zahlen["artikel"] += 1
        zeilen.append([a.nummer, a.herstellernummer, a.bezeichnung, _z(ek_vorher.get(a.pk)), _z(ek), quelle,
                       *[x for s in STUFEN for x in (_z(alt[s]), _z(neu[s]))], _prozent(alt[1], neu[1])])
    Artikel.objects.bulk_update(geaendert, ["vk1", "vk2", "vk3"], batch_size=500)
    for s in STUFEN:  # „VK fest“ je Mandant (Preis-Radar) passt zur Umstellung: der VK folgt jetzt dem EK
        for i in range(0, len(mandant_aus[s]), 500):
            ArtikelMandant.objects.filter(artikel_id__in=mandant_aus[s][i:i + 500]).update(**{f"vk_fix{s}": False})
    return zeilen, zahlen


def _z(wert):
    return "" if wert is None else f"{wert:.2f}".replace(".", ",")


def _prozent(alt, neu):
    if not alt or neu is None or alt == neu:
        return ""
    return f"{(Decimal(neu) - alt) / alt * 100:+.1f} %".replace(".", ",")


class Command(BaseCommand):
    help = "EK aus der Preisliste übernehmen und feste VK1–VK3 auf Aufschlag umstellen. Ohne --ausfuehren nur Vorschau."

    def add_arguments(self, parser):
        parser.add_argument("--ausfuehren", action="store_true", help="wirklich speichern (sonst nur Vorschau)")
        parser.add_argument("--liste", default="preise_aufschlag.csv", help="CSV mit alt/neu je Artikel (Standard: preise_aufschlag.csv)")
        parser.add_argument("--nur-preisliste", action="store_true",
                            help="nur Artikel umstellen, deren EK aus einer Preisliste kommt (alte manuelle EKs behalten ihren festen VK)")
        parser.add_argument("--mit-gruppen", action="store_true", help="auch G-Artikel (Gruppen) auf Aufschlag umstellen")
        parser.add_argument("--ohne-ek-uebernahme", action="store_true", help="den günstigsten Preislisten-EK nicht übernehmen")

    def handle(self, *args, ausfuehren=False, liste="preise_aufschlag.csv", nur_preisliste=False, ohne_ek_uebernahme=False, mit_gruppen=False, **opts):
        try:
            with transaction.atomic():
                zeilen, zahlen = umstellen(nur_preisliste=nur_preisliste, ek_uebernehmen=not ohne_ek_uebernahme, mit_gruppen=mit_gruppen)
                if not ausfuehren:
                    raise Vorschau
        except Vorschau:
            pass
        with open(liste, "w", newline="", encoding="utf-8-sig") as f:  # mit BOM: Excel erkennt die Umlaute
            w = csv.writer(f, delimiter=";")
            w.writerow(KOPF)
            w.writerows(zeilen)
        self.stdout.write(("GESPEICHERT" if ausfuehren else "VORSCHAU – nichts gespeichert") + "\n"
                          f"  EK aus Preisliste übernommen: {zahlen['ek_neu']} Artikel\n"
                          f"  VK auf Aufschlag umgestellt:  {zahlen['artikel']} Artikel ({zahlen['stufen']} Preisstufen)\n"
                          f"  fester VK bleibt (kein EK oder Aufschlag): {zahlen['bleibt_ohne_ek']} Artikel\n"
                          + (f"  übersprungen (EK nicht aus Preisliste): {zahlen['bleibt_nicht_preisliste']} Artikel\n" if nur_preisliste else "")
                          + f"  Liste alt/neu: {liste}")
