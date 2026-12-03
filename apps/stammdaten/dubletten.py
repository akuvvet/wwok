"""Artikel-Dubletten (Wunsch des Nutzers 03.12.2026).

Anlass: Artikel 24152 war eine Dublette von 23903 (gleiche Herstellernummer, EAN und Hersteller). Der Preislistenimport
(apps/einkauf/preislisten.py, artikel_zuordnen) hängt jede Lieferantenzeile nur an den ältesten passenden Artikel – die
Dublette bekam deshalb nie Preise. Als Dublette gilt hier, was der Import für denselben Artikel hält:
- gleiche EAN, oder
- gleiche Herstellernummer (ohne Groß-/Kleinschreibung und Randleerzeichen) zusammen mit gleichem Hersteller oder gleicher
  EAN (wie apps/einkauf/services.py gleicher_artikel; Herstellernummern allein sind nicht eindeutig).
Nur Warnung und Liste – gesperrt wird nichts.
"""
from django.db.models import Count
from django.db.models.functions import Lower, Trim

from apps.einkauf.services import gleicher_artikel

from .models import Artikel


def _hnr(wert) -> str:
    return (wert or "").strip().lower()


def ist_dublette(a_hnr, a_hersteller, a_ean, b_hnr, b_hersteller, b_ean) -> bool:
    a_ean, b_ean = (a_ean or "").strip(), (b_ean or "").strip()
    if a_ean and a_ean == b_ean:
        return True
    return bool(_hnr(a_hnr)) and _hnr(a_hnr) == _hnr(b_hnr) and gleicher_artikel(a_hersteller or "", a_ean, b_hersteller or "", b_ean)


def dubletten_zu(herstellernummer="", hersteller="", ean="", ausser_pk=None, anzahl=3) -> list:
    """Vorhandene Artikel, die Dubletten der angegebenen Werte wären (für die Warnung in der Artikelmaske)."""
    ean, hnr = (ean or "").strip(), _hnr(herstellernummer)
    if not ean and not hnr:
        return []
    qs = Artikel.objects.select_related("hersteller").order_by("pk")
    if ausser_pk:
        qs = qs.exclude(pk=ausser_pk)
    kandidaten = []
    if ean:
        kandidaten += list(qs.filter(ean=ean))
    if hnr:
        kandidaten += list(qs.annotate(_h=Lower(Trim("herstellernummer"))).filter(_h=hnr))
    treffer, gesehen = [], set()
    for a in sorted(kandidaten, key=lambda a: a.pk):
        if a.pk in gesehen:
            continue
        gesehen.add(a.pk)
        if ist_dublette(herstellernummer, hersteller, ean, a.herstellernummer, a.hersteller.name if a.hersteller_id else "", a.ean):
            treffer.append(a)
    return treffer[:anzahl]


def gruppen() -> list:
    """Alle Dublettengruppen im Bestand: [[Artikel, …], …], je Gruppe nach Anlage (pk) sortiert – der erste ist der, den der
    Preisimport versorgt. Vorauswahl in der Datenbank (nur mehrfach vorkommende EAN/Herstellernummern), Rest in Python."""
    eans = (Artikel.objects.exclude(ean="").values("ean").annotate(n=Count("id")).filter(n__gt=1).values_list("ean", flat=True))
    hnrs = (Artikel.objects.exclude(herstellernummer="").annotate(_h=Lower(Trim("herstellernummer"))).values("_h")
            .annotate(n=Count("id")).filter(n__gt=1).values_list("_h", flat=True))
    kandidaten = {a.pk: a for a in Artikel.objects.select_related("hersteller").filter(ean__in=list(eans))}
    kandidaten.update({a.pk: a for a in Artikel.objects.select_related("hersteller").annotate(_h=Lower(Trim("herstellernummer")))
                       .filter(_h__in=[h for h in hnrs if h])})
    eltern = {pk: pk for pk in kandidaten}

    def wurzel(pk):
        while eltern[pk] != pk:
            eltern[pk] = eltern[eltern[pk]]
            pk = eltern[pk]
        return pk

    nach_schluessel = {}
    for a in kandidaten.values():
        if a.ean.strip():
            nach_schluessel.setdefault(("ean", a.ean.strip()), []).append(a)
        if _hnr(a.herstellernummer):
            nach_schluessel.setdefault(("hnr", _hnr(a.herstellernummer)), []).append(a)
    for liste in nach_schluessel.values():
        for i, a in enumerate(liste):
            for b in liste[i + 1:]:
                if ist_dublette(a.herstellernummer, a.hersteller.name if a.hersteller_id else "", a.ean,
                                b.herstellernummer, b.hersteller.name if b.hersteller_id else "", b.ean):
                    eltern[wurzel(a.pk)] = wurzel(b.pk)
    sammlung = {}
    for pk in kandidaten:
        sammlung.setdefault(wurzel(pk), []).append(kandidaten[pk])
    ergebnis = [sorted(g, key=lambda a: a.pk) for g in sammlung.values() if len(g) > 1]
    return sorted(ergebnis, key=lambda g: g[0].nummer)


def anzahl() -> int:
    return len(gruppen())
