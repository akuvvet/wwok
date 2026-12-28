"""Abweichungen Bestellung / Wareneingang / Rechnung (Wunsch des Nutzers 28.12.2026, Idee aus Mention): eine Auswertung im Einkauf.

- Preis: gebuchte Wareneingangspositionen, deren EK vom EK der Bestellposition abweicht (ab 1 Cent je Stück).
- Menge: Bestellpositionen mit Überlieferung (geliefert mehr als bestellt) und Bestellungen, deren Rest mit „Rest schließen“
  gestrichen wurde (Minderlieferung; die Menge steht danach nur noch in der internen Notiz, siehe services.rest_schliessen).
- Rechnung: Lieferantenrechnungen, deren Netto vom Wareneingang abweicht (Lieferantenrechnung.abgleich), offen oder bestätigt.

Zeitraum: Datum des Wareneingangs, der Bestellung bzw. der Rechnung. Nur lesend."""
import re
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.contrib import messages
from django.db.models import F
from django.shortcuts import render
from django.utils import timezone

from apps.kern.auswertungen import _datum, schnellwahl
from apps.stammdaten.models import Lieferant
from apps.verkauf.views import mit_mandant

from .models import BestellPosition, BestellStatus, Bestellung, Lieferantenrechnung, WareneingangPosition

CENT = Decimal("0.01")
REST_ZEILE = re.compile(r"^Rest nicht mehr lieferbar \((\d{2})\.(\d{2})\.(\d{4})\): (.+)$")


def _cent(wert) -> Decimal:
    return wert.quantize(CENT, rounding=ROUND_HALF_UP)


def preisabweichungen(mandant, von, bis, lieferant_id=None) -> list:
    liste = (WareneingangPosition.objects
             .filter(wareneingang__mandant=mandant, wareneingang__gebucht=True, wareneingang__datum__range=(von, bis),
                     bestellposition__isnull=False)
             .exclude(ek=F("bestellposition__ek"))
             .select_related("wareneingang__lieferant", "bestellposition__bestellung", "artikel")
             .order_by("-wareneingang__datum", "-id"))
    if lieferant_id:
        liste = liste.filter(wareneingang__lieferant_id=lieferant_id)
    zeilen = []
    for p in liste:
        bestellt = p.bestellposition.ek
        diff = p.ek - bestellt
        if abs(diff) < CENT:  # Rundung in der 3./4. Nachkommastelle ist keine Abweichung
            continue
        p.ek_bestellt, p.diff_stueck = bestellt, diff
        p.diff_prozent = (diff / bestellt * 100).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP) if bestellt else None
        p.diff_gesamt = _cent(diff * p.menge)
        zeilen.append(p)
    return zeilen


def ueberlieferungen(mandant, von, bis, lieferant_id=None) -> list:
    liste = (BestellPosition.objects
             .filter(bestellung__mandant=mandant, bestellung__datum__range=(von, bis), geliefert__gt=F("menge"))
             .exclude(bestellung__status=BestellStatus.STORNIERT)
             .select_related("bestellung__lieferant", "artikel", "preisliste_artikel").order_by("-bestellung__datum", "-id"))
    if lieferant_id:
        liste = liste.filter(bestellung__lieferant_id=lieferant_id)
    zeilen = list(liste)
    for p in zeilen:
        p.mehr = p.geliefert - p.menge
        p.mehr_wert = _cent(p.mehr * p.ek)
    return zeilen


def rest_gestrichen(mandant, von, bis, lieferant_id=None) -> list:
    """Bestellungen mit „Rest nicht mehr lieferbar (Datum): …“ in der Notiz; das Datum der Zeile entscheidet über den Zeitraum."""
    liste = (Bestellung.objects.filter(mandant=mandant, notiz__contains="Rest nicht mehr lieferbar")
             .select_related("lieferant").order_by("-datum", "-id"))
    if lieferant_id:
        liste = liste.filter(lieferant_id=lieferant_id)
    zeilen = []
    for b in liste:
        for zeile in b.notiz.splitlines():
            treffer = REST_ZEILE.match(zeile.strip())
            if not treffer:
                continue
            tag = date(int(treffer[3]), int(treffer[2]), int(treffer[1]))
            if von <= tag <= bis:
                zeilen.append({"bestellung": b, "datum": tag, "gestrichen": treffer[4]})
    return zeilen


def rechnungsabweichungen(mandant, von, bis, lieferant_id=None, nur_offene=False) -> list:
    liste = (Lieferantenrechnung.objects.filter(mandant=mandant, datum__range=(von, bis), wareneingaenge__isnull=False)
             .distinct().select_related("lieferant").prefetch_related("wareneingaenge__positionen").order_by("-datum", "-id"))
    if lieferant_id:
        liste = liste.filter(lieferant_id=lieferant_id)
    zeilen = []
    for r in liste:
        a = r.abgleich()
        if a["ok"] or (nur_offene and not a["offen"]):
            continue
        r.abgleich_daten = a
        zeilen.append(r)
    return zeilen


@mit_mandant
def abweichungen(request):
    heute = timezone.localdate()
    von, bis = heute - timedelta(days=90), heute
    g = request.GET
    if g.get("von") or g.get("bis"):
        a, b = _datum(g.get("von")), _datum(g.get("bis"))
        if a and b and a <= b:
            von, bis = a, b
        else:
            messages.error(request, "Zeitraum ungültig: „von“ und „bis“ als Datum eintragen, „von“ darf nicht nach „bis“ liegen.")
    lieferant = g.get("lieferant", "")
    lieferant_id = int(lieferant) if lieferant.isdigit() else None
    nur_offene = g.get("nur_offene") == "1"
    preis = preisabweichungen(request.mandant, von, bis, lieferant_id)
    mehr = ueberlieferungen(request.mandant, von, bis, lieferant_id)
    weniger = rest_gestrichen(request.mandant, von, bis, lieferant_id)
    rechnung = rechnungsabweichungen(request.mandant, von, bis, lieferant_id, nur_offene)
    zusatz = (f"&lieferant={lieferant_id}" if lieferant_id else "") + ("&nur_offene=1" if nur_offene else "")
    schnell = [("90", "Letzte 90 Tage", heute - timedelta(days=90), heute), *schnellwahl(heute)]
    return render(request, "einkauf/abweichungen.html", {
        "von": von, "bis": bis, "lieferant": lieferant_id, "nur_offene": nur_offene,
        "lieferanten": Lieferant.objects.filter(bestellungen__mandant=request.mandant).distinct().order_by("name1"),
        "preis": preis, "preis_summe": sum((p.diff_gesamt for p in preis), Decimal("0")),
        "mehr": mehr, "weniger": weniger,
        "rechnung": rechnung, "rechnung_summe": sum((r.abgleich_daten["differenz"] for r in rechnung), Decimal("0")),
        "rechnung_offen": sum(1 for r in rechnung if r.abgleich_daten["offen"]),
        "schnell": [{"text": t, "url": f"?von={a.isoformat()}&bis={b.isoformat()}{zusatz}", "aktiv": (a, b) == (von, bis)}
                    for _, t, a, b in schnell]})
