"""Belegliste für das Kontierungsbüro (Vorgabe des Nutzers 25.12.2026): je Monat eine CSV „Ausgang“ (Kundenrechnungen und
Gutschriften) und eine CSV „Eingang“ (Lieferantenrechnungen), im Spaltenaufbau der bisherigen Mention-Dateien.

Welche Belege in einen Monat gehören, stellt der Mandant ein (Verwaltung → Mandanten → DATEV und Konten):
- nach Rechnungsdatum (Soll-Versteuerung, OKAY): alle Belege mit Rechnungsdatum im Zeitraum;
- nach Zahlung (Ist-Versteuerung, ZONE): Belege, die im Zeitraum vollständig bezahlt bzw. ausgeglichen wurden – jede
  Rechnung genau einmal, im Monat der letzten Zahlung. Das Datum in der Datei bleibt das Rechnungsdatum.
Der DATEV-Buchungsstapel (datev.py) bleibt davon unberührt."""
import csv
import io
from decimal import Decimal

from apps.kern.csv_text import csv_text
from apps.verkauf.models import Beleg, Belegart

from .models import Anzahlungsverrechnung, Gutschriftverrechnung, Zahlung
from .services import gutschrift_rest, offen

SPALTEN = ["Umsatz in Euro", "Steuerschlüssel", "Gegenkonto", "Beleg1", "Beleg2", "Datum", "Konto", "Kost1", "Kost2",
           "Skonto in Euro", "Buchungstext", "Umsatzsteuer-ID", "Zusatzart", "Zusatzinformation"]
GEGENKONTO, KONTO = "3400", "1000"  # fest wie in den Musterdateien des Kontierungsbüros (Eingang und Ausgang)
CENT = Decimal("0.01")
NACH_ZAHLUNG = "zahlung"


def betrag_text(betrag: Decimal) -> str:
    """Punkt als Dezimalzeichen, ohne überflüssige Nullen, mindestens eine Nachkommastelle (254.07, 452.2, 5950.0) – so
    liest das Kontierungsbüro die Dateien bisher ein."""
    text = f"{betrag.quantize(CENT):f}".rstrip("0")
    return text + "0" if text.endswith(".") else text


def zeile(betrag, nummer, datum, name, ust_id="") -> list:
    return [betrag_text(betrag), "", GEGENKONTO, csv_text(nummer), "", datum.strftime("%d.%m.%Y"), KONTO, "", "", "", csv_text(name),
            csv_text(ust_id or ""), "", ""]


def _letzte_buchung(beleg):
    """Datum der letzten Zahlung oder Verrechnung am Beleg (None = keine)."""
    tage = list(beleg.zahlungen.values_list("datum", flat=True))
    if beleg.art == Belegart.GUTSCHRIFT:
        tage += list(beleg.verrechnungen.values_list("datum", flat=True))
    else:
        tage += list(beleg.gutschrift_verrechnungen.values_list("datum", flat=True))
        tage += list(beleg.anzahlungen.values_list("datum", flat=True))
    return max(tage) if tage else None


def _ausgeglichen(beleg) -> bool:
    return (gutschrift_rest(beleg) if beleg.art == Belegart.GUTSCHRIFT else offen(beleg)) < CENT


def ausgang_belege(mandant, von, bis) -> list:
    belege = Beleg.objects.filter(mandant=mandant, abgeschlossen=True, art__in=[Belegart.RECHNUNG, Belegart.GUTSCHRIFT]) \
        .select_related("kunde")
    if mandant.belegexport_nach != NACH_ZAHLUNG:
        return list(belege.filter(belegdatum__range=(von, bis)).order_by("belegdatum", "id"))
    zeitraum = {"mandant": mandant, "datum__range": (von, bis)}
    bewegt = set(Zahlung.objects.filter(**zeitraum).values_list("beleg_id", flat=True))
    for rechnung, gutschrift in Gutschriftverrechnung.objects.filter(**zeitraum).values_list("rechnung_id", "gutschrift_id"):
        bewegt.update((rechnung, gutschrift))
    bewegt.update(Anzahlungsverrechnung.objects.filter(**zeitraum).values_list("rechnung_id", flat=True))
    treffer = []
    for b in belege.filter(pk__in=bewegt).order_by("belegdatum", "id"):
        letzte = _letzte_buchung(b)
        if letzte and von <= letzte <= bis and _ausgeglichen(b):  # im Zeitraum fertig bezahlt, nicht nur angezahlt
            treffer.append(b)
    return treffer


def ausgang(mandant, von, bis) -> list:
    """Kundenrechnungen (plus) und Gutschriften (minus), brutto."""
    return [zeile(b.summe_brutto if b.art == Belegart.RECHNUNG else -b.summe_brutto, b.nummer, b.belegdatum, b.kunde.name1,
                  b.kunde.ust_id) for b in ausgang_belege(mandant, von, bis)]


def eingang(mandant, von, bis) -> list:
    """Lieferantenrechnungen brutto (in Euro); Beleg1 ist die Rechnungsnummer des Lieferanten."""
    from apps.einkauf.models import Lieferantenrechnung, RechnungStatus
    rechnungen = Lieferantenrechnung.objects.filter(mandant=mandant).select_related("lieferant")
    if mandant.belegexport_nach == NACH_ZAHLUNG:
        rechnungen = rechnungen.filter(status=RechnungStatus.BEZAHLT, bezahlt_am__range=(von, bis))
    else:
        rechnungen = rechnungen.filter(datum__range=(von, bis))
    return [zeile(r.brutto, r.rechnungsnummer, r.datum, r.lieferant.name1, getattr(r.lieferant, "ust_id", ""))
            for r in rechnungen.order_by("datum", "id")]


def csv_datei(zeilen) -> bytes:
    ausgabe = io.StringIO()
    schreiber = csv.writer(ausgabe, delimiter=";", quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    schreiber.writerow(SPALTEN)
    schreiber.writerows(zeilen)
    return ausgabe.getvalue().encode("utf-8")
