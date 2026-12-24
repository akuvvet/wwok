"""Seiten „Angebote nachfassen“ und Sammellauf der wiederkehrenden Bestellungen; die Fachlogik liegt in nachfassen.py und
abolauf.py."""
from django.contrib import messages
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from apps.kern.zeitlimit import OFFEN_TEXT, Zeitlimit

from . import abolauf, nachfassen
from .mail import SAMMELVERSAND_MAX, MailFehler
from .models import Beleg, Belegart
from .views import mit_mandant

ABO_SITZUNG = "abolauf"


def _ids(request) -> set:
    return {int(i) for i in request.POST.getlist("auswahl") if i.isdigit()}


@mit_mandant
def angebote_nachfassen(request):
    return render(request, "verkauf/nachfassen.html", {
        "zeilen": nachfassen.kandidaten(request.mandant), "tage": nachfassen.NACHFASS_TAGE, "sammel_max": SAMMELVERSAND_MAX})


@mit_mandant
@require_POST
def angebote_nachfassen_senden(request):
    ids = _ids(request)
    if not ids:
        messages.error(request, "Kein Angebot ausgewählt.")
        return redirect("verkauf:nachfassen")
    uhr = Zeitlimit()
    mit_adresse = [z for z in nachfassen.kandidaten(request.mandant) if z["beleg"].pk in ids and z["an"]]
    gesendet = 0
    for i, z in enumerate(mit_adresse[:SAMMELVERSAND_MAX]):
        if uhr.abgelaufen():
            messages.warning(request, f"{len(mit_adresse[:SAMMELVERSAND_MAX]) - i} Angebot(e): {OFFEN_TEXT}")
            break
        try:
            gesendet += nachfassen.nachfassen(z, request.user)
        except MailFehler as fehler:
            messages.error(request, f"{z['beleg'].nummer} ({z['beleg'].kunde.name1}): {fehler}")
    if gesendet:
        messages.success(request, f"{gesendet} Nachfassmail(s) gesendet.")
    rest = len(mit_adresse) - SAMMELVERSAND_MAX
    if rest > 0:
        messages.warning(request, f"Höchstens {SAMMELVERSAND_MAX} Mails je Lauf: {rest} Angebot(e) bleiben in der Liste.")
    return redirect("verkauf:nachfassen")


@mit_mandant
@require_POST
def angebot_nicht_nachfassen(request, beleg_id):
    beleg = get_object_or_404(Beleg, pk=beleg_id, mandant=request.mandant, art=Belegart.ANGEBOT)
    try:
        nachfassen.nicht_nachfassen(beleg, request.user)
        messages.success(request, f"{beleg} wird nicht nachgefasst.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("verkauf:nachfassen")


@mit_mandant
@require_POST
def abos_abrechnen(request):
    ids = _ids(request)
    if not ids:
        messages.error(request, "Keine Bestellung ausgewählt.")
        return redirect("verkauf:abos")
    stand = abolauf.lauf_beginnen(request.mandant, ids, mail=request.POST.get("mail") == "1")
    return _abo_abarbeiten(request, {**stand, "mandant": request.mandant.pk})


def _abo_stand(request):
    """Der letzte Abo-Lauf dieses Mandanten aus der Sitzung, sonst None."""
    stand = request.session.get(ABO_SITZUNG)
    return stand if stand and stand.get("mandant") == request.mandant.pk else None


def _abo_abarbeiten(request, stand):
    def sichern():  # sofort speichern: nach einem Abbruch der Anfrage bleibt der Stand erhalten
        request.session[ABO_SITZUNG] = stand
        request.session.save()

    abolauf.lauf_fortsetzen(request.mandant, stand, request.user, sichern)
    sichern()
    return redirect("verkauf:abos_ergebnis")  # Neuladen der Ergebnisseite rechnet nichts noch einmal ab


@mit_mandant
@require_POST
def abos_weiter(request):
    """Nächster Teil eines Laufs, der in einer Anfrage nicht fertig wurde."""
    stand = _abo_stand(request)
    if not stand or not stand["offen"]:
        return redirect("verkauf:abos_ergebnis")
    return _abo_abarbeiten(request, stand)


@mit_mandant
def abos_ergebnis(request):
    stand = _abo_stand(request)
    if not stand:
        return redirect("verkauf:abos")
    zeilen = stand["zeilen"]
    return render(request, "verkauf/abolauf_ergebnis.html", {
        "ergebnis": zeilen, "offen": len(stand["offen"]), "berechnet": sum(1 for e in zeilen if e["rechnung"]),
        "uebersprungen": sum(1 for e in zeilen if not e["rechnung"])})
