"""Seite „Kennzahlen“ je Mandant (Wunsch des Nutzers 25.12.2026, Idee aus der Mention-Kennzahlenansicht): alle wichtigen Zahlen
auf einen Blick, für einen frei wählbaren Zeitraum, mit Verweis auf die Liste dahinter.

Fachliche Festlegungen (dieselben Zahlen wie Dashboard, Auswertungen und Offene Posten):
- Umsatz = abgeschlossene Rechnungen minus abgeschlossene Gutschriften nach Belegdatum (dashboard.umsatzbelege), netto und brutto.
  Vergleich mit dem gleich langen Zeitraum direkt davor. Rohertrag wie in den Auswertungen (heutiger EK).
- Aufteilung nach Zahlungsbedingung des Belegs und nach Abholung/Versand: Abholung heißt, die Versandart enthält
  „abhol“ oder „ohne Versand“ (wie die Versandliste), leere Versandart = „ohne Angabe“.
- Stichtagswerte (heute, unabhängig vom Zeitraum): offene Posten Kunden (davon überfällig, Kunden über dem Kreditlimit),
  offene Kundenbestellungen (davon Vorkasse), offene Lieferantenbestellungen und -rechnungen, gebuchte Wareneingänge
  ohne Lieferantenrechnung, Lagerwert.
- Im Zeitraum: Einkauf (Lieferantenrechnungen nach Rechnungsdatum), Versendungen nach Versanddatum.
Zugriff wie Dashboard und Auswertungen: jeder angemeldete Benutzer mit gewähltem Mandanten.
"""
from datetime import date, timedelta
from decimal import Decimal

from django.contrib import messages
from django.db.models import Count, DecimalField, ExpressionWrapper, F, Q, Sum
from django.db.models.functions import Coalesce
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone

from apps.einkauf.models import Lieferantenrechnung, Wareneingang
from apps.finanzen import services as fin
from apps.stammdaten.models import KundeMandant
from apps.verkauf.models import Belegart, Versand
from apps.verkauf.versandliste import OHNE_VERSAND
from apps.verkauf.views import mit_mandant

from . import dashboard as db
from .auswertungen import _datum, rohertrag_kunden, schnellwahl

NULL = Decimal("0")
LISTE_HOECHSTENS = 10  # Einträge in den aufklappbaren Listen der Kacheln


def vorzeitraum(von: date, bis: date):
    """Gleich langer Zeitraum direkt davor."""
    tage = (bis - von).days + 1
    return von - timedelta(days=tage), von - timedelta(days=1)


def _brutto_mit_vorzeichen():
    from django.db.models import Case, Value, When
    return Case(When(art=Belegart.RECHNUNG, then=F("summe_brutto")),
                When(art=Belegart.GUTSCHRIFT, then=F("summe_brutto") * Value(Decimal("-1"))),
                default=db.NULL, output_field=db.GELD)


def versandweg(versandart: str) -> str:
    text = (versandart or "").strip().lower()
    if not text:
        return "ohne Angabe"
    return "Abholung / ohne Versand" if any(w in text for w in OHNE_VERSAND) else "Versand"


def _anteile(summen: dict) -> list:
    """{Name: netto} → Zeilen absteigend mit Prozent vom Gesamtbetrag (nur positive Beträge zählen für den Anteil)."""
    gesamt = sum((b for b in summen.values() if b > 0), NULL)
    return [{"name": n, "netto": b, "prozent": (b / gesamt * 100).quantize(Decimal("0.1")) if gesamt and b > 0 else None}
            for n, b in sorted(summen.items(), key=lambda e: -e[1])]


def umsatz_block(mandant, von, bis) -> dict:
    belege = db.umsatzbelege(mandant, von, bis)
    erg = belege.aggregate(netto=Coalesce(Sum(db.NETTO_MIT_VORZEICHEN), db.NULL), brutto=Coalesce(Sum(_brutto_mit_vorzeichen()), db.NULL),
                           rechnungen=Count("pk", filter=Q(art=Belegart.RECHNUNG)), gutschriften=Count("pk", filter=Q(art=Belegart.GUTSCHRIFT)),
                           gs_netto=Coalesce(Sum("summe_netto", filter=Q(art=Belegart.GUTSCHRIFT)), db.NULL))
    davor = db.umsatz(mandant, *vorzeitraum(von, bis))
    zahlung, weg = {}, {}
    for z in belege.values("zahlungsbedingung__bezeichnung", "versandart").annotate(s=Sum(db.NETTO_MIT_VORZEICHEN)):
        name = z["zahlungsbedingung__bezeichnung"] or "ohne Zahlungsbedingung"
        zahlung[name] = zahlung.get(name, NULL) + z["s"]
        w = versandweg(z["versandart"])
        weg[w] = weg.get(w, NULL) + z["s"]
    ertrag = rohertrag_kunden(mandant, von, bis)["summe"]
    return {**erg, "vorher": davor["netto"], "veraenderung": db.veraenderung(erg["netto"], davor["netto"]),
            "vorher_von": vorzeitraum(von, bis)[0], "vorher_bis": vorzeitraum(von, bis)[1],
            "rohertrag": ertrag["rohertrag"], "marge": ertrag["marge"], "ek_luecke": ertrag["luecke"],
            "zahlung": _anteile(zahlung), "weg": _anteile(weg)}


def ueber_kreditlimit(mandant) -> list:
    """Kunden, deren offene Posten (Rechnungen minus freie Gutschriften, wie Offene Posten) über dem Kreditlimit liegen."""
    limits = dict(KundeMandant.objects.filter(mandant=mandant, kreditlimit__gt=0).values_list("kunde_id", "kreditlimit"))
    if not limits:
        return []
    offen, namen = {}, {}
    for z in fin.offene_rechnungen(mandant) + fin.offene_gutschriften(mandant):
        k = z["beleg"].kunde
        if k.pk in limits:
            offen[k.pk] = offen.get(k.pk, NULL) + z["offen"]
            namen[k.pk] = k
    zeilen = [{"kunde": namen[pk], "offen": b, "limit": limits[pk], "ueber": b - limits[pk],
               "url": reverse("verkauf:kunde", args=[pk])} for pk, b in offen.items() if b > limits[pk]]
    return sorted(zeilen, key=lambda z: -z["ueber"])


def kunden_block(mandant, heute) -> dict:
    posten = db.offene_posten(mandant, heute)
    ueber = ueber_kreditlimit(mandant)
    offen = db.kundenbestellungen_offen(mandant).order_by()
    alle = offen.aggregate(anzahl=Count("pk"), netto=Coalesce(Sum("summe_netto"), db.NULL))
    vorkasse = offen.filter(zahlungsbedingung__vorkasse=True).aggregate(anzahl=Count("pk"), netto=Coalesce(Sum("summe_netto"), db.NULL))
    return {"posten": posten, "ueber_limit": ueber[:LISTE_HOECHSTENS], "ueber_limit_anzahl": len(ueber),
            "ueber_limit_betrag": sum((z["ueber"] for z in ueber), NULL), "bestellungen": alle, "vorkasse": vorkasse}


def wareneingaenge_ohne_rechnung(mandant):
    wert = ExpressionWrapper(F("positionen__menge") * F("positionen__ek"), output_field=DecimalField(max_digits=16, decimal_places=4))
    return (Wareneingang.objects.filter(mandant=mandant, gebucht=True, rechnungen__isnull=True).select_related("lieferant")
            .annotate(wert=Coalesce(Sum(wert), NULL, output_field=DecimalField(max_digits=16, decimal_places=4))).order_by("datum", "pk"))


def lieferanten_block(mandant, von, bis, heute) -> dict:
    offen = db.lieferanten(mandant, heute)
    einkauf = Lieferantenrechnung.objects.filter(mandant=mandant, datum__gte=von, datum__lte=bis).order_by().aggregate(
        anzahl=Count("pk"), netto=Coalesce(Sum("netto"), db.NULL))
    ohne = list(wareneingaenge_ohne_rechnung(mandant))
    return {**offen, "einkauf": einkauf, "ohne_rechnung": ohne[:LISTE_HOECHSTENS], "ohne_rechnung_anzahl": len(ohne),
            "ohne_rechnung_wert": sum((w.wert for w in ohne), NULL).quantize(db.CENT)}


def versand_block(mandant, von, bis) -> dict:
    namen = dict(Versand.DIENSTE)
    zeilen = [{"name": namen.get(z["dienst"], z["dienst"]), "anzahl": z["anzahl"], "porto": z["porto"]}
              for z in Versand.objects.filter(beleg__mandant=mandant, versendet_am__gte=von, versendet_am__lte=bis).order_by()
              .values("dienst").annotate(anzahl=Count("pk"), porto=Sum("porto")).order_by("-anzahl")]
    return {"zeilen": zeilen, "anzahl": sum(z["anzahl"] for z in zeilen)}


def cockpit(mandant, von, bis, heute) -> dict:
    return {"umsatz": umsatz_block(mandant, von, bis), "kunden": kunden_block(mandant, heute),
            "lieferanten": lieferanten_block(mandant, von, bis, heute), "lager": db.lagerwert(mandant),
            "versand": versand_block(mandant, von, bis)}


@mit_mandant
def kennzahlen(request):
    heute = timezone.localdate()
    von, bis = heute.replace(day=1), heute
    g = request.GET
    if g.get("von") or g.get("bis"):
        a, b = _datum(g.get("von")), _datum(g.get("bis"))
        if a and b and a <= b:
            von, bis = a, b
        else:
            messages.error(request, "Zeitraum ungültig: „von“ und „bis“ als Datum eintragen, „von“ darf nicht nach „bis“ liegen.")
    schnell = [("heute", "Heute", heute, heute), *schnellwahl(heute)]
    return render(request, "kern/kennzahlen.html", {
        "von": von, "bis": bis, "heute": heute, **cockpit(request.mandant, von, bis, heute),
        "schnell": [{"text": t, "url": f"?von={a.isoformat()}&bis={b.isoformat()}", "aktiv": (a, b) == (von, bis)}
                    for _, t, a, b in schnell]})
