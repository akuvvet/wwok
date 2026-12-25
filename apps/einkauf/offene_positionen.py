"""Offene Bestellpositionen (Wunsch des Nutzers 25.12.2026, Idee aus Mention „Bestellpositionen“): alle noch nicht gelieferten
Positionen aller Lieferanten-Bestellungen in einer Liste – Artikel, Lieferant, bestellt, geliefert, offen, offener Wert, Termin.

Offen ist eine Position einer bestellten oder teilweise gelieferten Bestellung, deren Menge größer als die gelieferte ist.
Nicht abgeschlossene Bestellungen (Entwürfe) zählen nur auf Wunsch mit; stornierte und vollständig gelieferte nie
(„Rest schließen“ setzt die Bestellung auf vollständig geliefert)."""
import csv
import io
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import DecimalField, ExpressionWrapper, F, Q, Sum
from django.http import HttpResponse
from django.shortcuts import render
from django.utils import timezone
from django.utils.http import content_disposition_header

from apps.kern.seiten import blaettern
from apps.stammdaten.models import Lieferant
from apps.verkauf.views import mit_mandant

from .models import BestellPosition, BestellStatus, WareneingangPosition

CENT = Decimal("0.01")
SORTIERUNGEN = {
    "termin": ("Liefertermin", ["bestellung__liefertermin", "bestellung__datum", "id"]),
    "datum": ("Bestelldatum (älteste zuerst)", ["bestellung__datum", "id"]),
    "lieferant": ("Lieferant", ["bestellung__lieferant__name1", "bestellung__datum", "id"]),
    "artikel": ("Artikel-Nr.", ["artikel__nummer", "preisliste_artikel__bestellnummer", "id"]),
}


def filtern(mandant, parameter) -> dict:
    """Die offenen Positionen des Mandanten nach den Filtern der Seite. Rückgabe: Abfrage, Filterwerte und Summen."""
    status = [BestellStatus.BESTELLT, BestellStatus.TEIL]
    entwuerfe = parameter.get("entwuerfe") == "1"
    if entwuerfe:
        status.append(BestellStatus.ENTWURF)
    liste = (BestellPosition.objects.filter(bestellung__mandant=mandant, bestellung__status__in=status, menge__gt=F("geliefert"))
             .select_related("bestellung__lieferant", "bestellung__aus_beleg__kunde", "artikel", "preisliste_artikel"))
    if not entwuerfe:
        liste = liste.filter(bestellung__vorlaeufig=False)
    lieferant = parameter.get("lieferant", "")
    if lieferant.isdigit():
        liste = liste.filter(bestellung__lieferant_id=int(lieferant))
    q = parameter.get("q", "").strip()
    for wort in q.split():
        liste = liste.filter(Q(artikel__nummer__icontains=wort) | Q(artikel__bezeichnung__icontains=wort)
                             | Q(preisliste_artikel__herstellernummer__icontains=wort) | Q(preisliste_artikel__ean=wort) | Q(bezeichnung__icontains=wort)
                             | Q(bestellnummer__icontains=wort) | Q(bestellung__nummer__icontains=wort))
    heute = timezone.localdate()
    ueberfaellig = parameter.get("ueberfaellig") == "1"
    if ueberfaellig:
        liste = liste.filter(bestellung__liefertermin__lt=heute)
    kunde = parameter.get("kunde") == "1"
    if kunde:
        liste = liste.filter(bestellung__aus_beleg__isnull=False)
    sortierung = parameter.get("sort", "termin")
    if sortierung not in SORTIERUNGEN:
        sortierung = "termin"
    liste = liste.order_by(*SORTIERUNGEN[sortierung][1])
    wert = ExpressionWrapper((F("menge") - F("geliefert")) * F("ek"), output_field=DecimalField(max_digits=18, decimal_places=4))
    summen = liste.aggregate(wert=Sum(wert))
    return {"liste": liste, "q": q, "lieferant": lieferant, "ueberfaellig": ueberfaellig, "kunde": kunde, "entwuerfe": entwuerfe,
            "sortierung": sortierung, "heute": heute, "anzahl": liste.count(),
            "summe": (summen["wert"] or Decimal("0")).quantize(CENT, rounding=ROUND_HALF_UP),
            "bestellungen": liste.values("bestellung_id").distinct().count()}


def ergaenzen(positionen, heute):
    """Je Position: offene Menge, offener Wert, überfällig und ob sie in einem noch nicht gebuchten Wareneingang steckt."""
    im_we = set(WareneingangPosition.objects.filter(bestellposition__in=[p.pk for p in positionen], wareneingang__gebucht=False)
                .values_list("bestellposition_id", flat=True))
    for p in positionen:
        p.rest = p.menge - p.geliefert
        p.rest_wert = (p.rest * p.ek).quantize(CENT, rounding=ROUND_HALF_UP)
        termin = p.bestellung.liefertermin
        p.ueberfaellig = bool(termin and termin < heute)
        p.im_wareneingang = p.pk in im_we
    return positionen


def _zahl(wert) -> str:
    """Menge ohne überflüssige Nullen, deutsches Komma."""
    return format(wert.normalize(), "f").replace(".", ",")


def _geld(wert) -> str:
    """Betrag mit zwei Nachkommastellen (EK mit mehr Stellen bleibt genau)."""
    return format(wert.quantize(CENT) if wert == wert.quantize(CENT) else wert.normalize(), "f").replace(".", ",")


def csv_datei(positionen) -> str:
    puffer = io.StringIO()
    schreiber = csv.writer(puffer, delimiter=";")
    schreiber.writerow(["Bestellung", "Bestelldatum", "Lieferant", "Artikel-Nr.", "Bezeichnung", "Bestellnr. Lieferant", "bestellt",
                        "geliefert", "offen", "EK netto", "offener Wert netto", "Liefertermin", "Kundenbeleg", "Kunde"])
    for p in positionen:
        b = p.bestellung
        schreiber.writerow([b.nummer or "nicht gespeichert", b.datum.strftime("%d.%m.%Y"), b.lieferant.name1, p.nummer, p.bezeichnung,
                            p.bestellnummer, _zahl(p.menge), _zahl(p.geliefert), _zahl(p.rest), _geld(p.ek), _geld(p.rest_wert),
                            b.liefertermin.strftime("%d.%m.%Y") if b.liefertermin else "",
                            b.aus_beleg.nummer if b.aus_beleg_id else "", b.aus_beleg.kunde.name1 if b.aus_beleg_id else ""])
    return "\ufeff" + puffer.getvalue()


@mit_mandant
def offene_bestellpositionen(request):
    daten = filtern(request.mandant, request.GET)
    if request.GET.get("export") == "csv":
        antwort = HttpResponse(csv_datei(ergaenzen(list(daten["liste"]), daten["heute"])), content_type="text/csv; charset=utf-8")
        antwort["Content-Disposition"] = content_disposition_header(True, f"offene-bestellpositionen-{daten['heute']:%Y-%m-%d}.csv")
        return antwort
    seite, parameter = blaettern(request, daten["liste"])
    seite.object_list = ergaenzen(list(seite.object_list), daten["heute"])
    lieferanten = Lieferant.objects.filter(bestellungen__mandant=request.mandant,
                                           bestellungen__status__in=[BestellStatus.BESTELLT, BestellStatus.TEIL, BestellStatus.ENTWURF]
                                           ).distinct().order_by("name1")
    filter_aktiv = bool(daten["q"] or daten["lieferant"] or daten["ueberfaellig"] or daten["kunde"] or daten["entwuerfe"])
    return render(request, "einkauf/offene_bestellpositionen.html", {
        **daten, "positionen": seite, "seite": seite, "parameter": parameter, "lieferanten": lieferanten,
        "sortierungen": [(k, v[0]) for k, v in SORTIERUNGEN.items()], "filter_aktiv": filter_aktiv,
        "export_parameter": request.GET.urlencode()})
