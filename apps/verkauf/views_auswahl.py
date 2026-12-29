"""Sammelaktionen der Liste „Alle Belege“; die Fachlogik liegt in belegauswahl.py."""
from django.contrib import messages
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import belegauswahl
from .views import mit_mandant

SITZUNG = "belege_mail_ergebnis"


def _auswahl(request):
    """(Belege, None) oder ([], Weiterleitung mit Meldung)."""
    belege = belegauswahl.auswahl(request.mandant, request.POST.getlist("auswahl"))
    if not belege:
        messages.error(request, "Keinen Beleg ausgewählt.")
    elif len(belege) > belegauswahl.AUSWAHL_MAX:
        messages.error(request, f"Höchstens {belegauswahl.AUSWAHL_MAX} Belege auf einmal.")
    else:
        return belege, None
    return [], redirect("verkauf:belege")


@mit_mandant
@require_POST
def belege_drucken(request):
    belege, zurueck = _auswahl(request)
    if zurueck:
        return zurueck
    druckbar, gesperrt = [], []
    for b in belege:
        grund = belegauswahl.druckgrund(b)
        if grund:
            gesperrt.append((b, grund))
        else:
            druckbar.append(b)
    pdf = None
    if druckbar and (not gesperrt or request.POST.get("trotzdem") == "1"):
        pdf, fehler = belegauswahl.gemeinsames_pdf(druckbar)
        gesperrt = fehler
        druckbar = [] if pdf is None else druckbar
    if pdf is None or (gesperrt and request.POST.get("trotzdem") != "1"):
        # nichts stillschweigend weglassen: erst zeigen, was fehlt, dann auf Wunsch den Rest drucken
        fehlend = {b.pk for b, _ in gesperrt}
        return render(request, "verkauf/belege_auswahl_ergebnis.html", {
            "druck": True, "uebrig": [b for b in druckbar if b.pk not in fehlend],
            "zeilen": [{"beleg_id": b.pk, "nummer": belegauswahl.bezeichnung(b), "kunde": b.kunde.name1, "ok": False,
                        "text": grund} for b, grund in gesperrt]})
    from apps.shop.status import rechnung_ausgegeben
    nicht = {b.pk for b, _ in gesperrt}
    for b in druckbar:
        if b.pk not in nicht:
            rechnung_ausgegeben(b)  # Shop-Bestellung: Lieferstatus „Versandt“
    antwort = HttpResponse(pdf, content_type="application/pdf")
    antwort["Content-Disposition"] = f'inline; filename="belege_{timezone.localdate():%Y%m%d}.pdf"'
    return antwort


@mit_mandant
@require_POST
def belege_mailen(request):
    belege, zurueck = _auswahl(request)
    if zurueck:
        return zurueck
    return _abarbeiten(request, {**belegauswahl.mail_beginnen(belege), "mandant": request.mandant.pk})


def _stand(request):
    """Der letzte Mail-Lauf dieses Mandanten aus der Sitzung, sonst None."""
    stand = request.session.get(SITZUNG)
    return stand if stand and stand.get("mandant") == request.mandant.pk else None


def _abarbeiten(request, stand):
    def sichern():  # sofort speichern: nach einem Abbruch der Anfrage bleibt der Stand erhalten
        request.session[SITZUNG] = stand
        request.session.save()

    belegauswahl.mail_fortsetzen(request.mandant, stand, request.user, sichern)
    sichern()
    return redirect("verkauf:belege_mail_ergebnis")  # Neuladen der Ergebnisseite sendet nichts noch einmal


@mit_mandant
@require_POST
def belege_mailen_weiter(request):
    """Nächster Teil eines Laufs, der in einer Anfrage nicht fertig wurde."""
    stand = _stand(request)
    if not stand or not stand.get("offen"):
        return redirect("verkauf:belege_mail_ergebnis")
    return _abarbeiten(request, stand)


@mit_mandant
def belege_mail_ergebnis(request):
    stand = _stand(request)
    if not stand:
        return redirect("verkauf:belege")
    zeilen, offen = stand["zeilen"], len(stand.get("offen", []))
    return render(request, "verkauf/belege_auswahl_ergebnis.html", {
        "druck": False, "zeilen": zeilen, "offen": offen, "gesendet": sum(1 for z in zeilen if z["ok"]),
        "nicht_gesendet": sum(1 for z in zeilen if not z["ok"]),
        "rest": [] if offen else [z["beleg_id"] for z in zeilen if z["rest"]]})


@mit_mandant
def belege_export(request, format):
    if format not in ("xlsx", "csv"):
        raise Http404
    zeilen = belegauswahl.export_zeilen(request.mandant, request.GET)
    if format == "csv":
        antwort = HttpResponse(belegauswahl.csv_export(zeilen), content_type="text/csv; charset=utf-8")
    else:
        antwort = HttpResponse(belegauswahl.xlsx_export(zeilen),
                               content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    antwort["Content-Disposition"] = f'attachment; filename="belege_{timezone.localdate():%Y%m%d}.{format}"'
    return antwort
