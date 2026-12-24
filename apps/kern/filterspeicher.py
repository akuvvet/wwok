"""Gespeicherte Filter einer Liste (Auftrag 24.12.2026): die gesetzten Query-Parameter unter einem Namen, je Benutzer und
Mandant. Eine weitere Liste braucht nur einen Eintrag in LISTEN, `**schnellwahl(request, "<Liste>")` im Kontext ihrer View und
`{% include "kern/_filter_schnellwahl.html" %}` in der Vorlage."""
from urllib.parse import parse_qsl, urlencode

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect
from django.urls import reverse
from django.views.decorators.http import require_POST

from .kontext import mandant_oder_none
from .models import GespeicherterFilter

LISTEN = {"belege": "verkauf:belege"}  # Listenname -> Adresse der Liste
NUR_ANZEIGE = ("seite", "pos", "pro_seite")  # kein Filter: wird nicht gespeichert
NAME_MAX = 60
PARAMETER_MAX = 1000
FILTER_JE_LISTE_MAX = 30


def bereinige(text: str) -> str:
    """Querystring ohne Blätter-Angaben, in einheitlicher Schreibweise; ValueError, wenn er zu lang ist."""
    paare = [(k, v) for k, v in parse_qsl(str(text or "").lstrip("?"), keep_blank_values=True) if k not in NUR_ANZEIGE]
    sauber = urlencode(paare)
    if len(sauber) > PARAMETER_MAX:
        raise ValueError("Die Filter sind zu lang zum Speichern.")
    return sauber


def _name(text: str) -> str:
    name = " ".join(str(text or "").split())
    if not name or len(name) > NAME_MAX:
        raise ValueError(f"Bitte einen Namen mit höchstens {NAME_MAX} Zeichen eingeben.")
    return name


def _eigene(benutzer, mandant, liste):
    return GespeicherterFilter.objects.filter(benutzer=benutzer, mandant=mandant, liste=liste)


def speichern(benutzer, mandant, liste: str, name: str, parameter: str):
    """Legt den Filter an oder überschreibt den gleichnamigen."""
    name, parameter = _name(name), bereinige(parameter)
    if not parameter:
        raise ValueError("Es ist kein Filter gesetzt.")
    eigene = _eigene(benutzer, mandant, liste)
    if not eigene.filter(name=name).exists() and eigene.count() >= FILTER_JE_LISTE_MAX:
        raise ValueError(f"Höchstens {FILTER_JE_LISTE_MAX} gespeicherte Filter je Liste.")
    return GespeicherterFilter.objects.update_or_create(
        benutzer=benutzer, mandant=mandant, liste=liste, name=name, defaults={"parameter": parameter})[0]


def umbenennen(eintrag, name: str):
    eintrag.name = _name(name)
    if _eigene(eintrag.benutzer, eintrag.mandant, eintrag.liste).exclude(pk=eintrag.pk).filter(name=eintrag.name).exists():
        raise ValueError(f"Den Filter „{eintrag.name}“ gibt es schon.")
    eintrag.save()


def schnellwahl(request, liste: str) -> dict:
    """Kontext für die Vorlage; „aktiv“ = die Seite zeigt genau diese Filter."""
    aktuell = [(k, v) for k, v in request.GET.items() if k not in NUR_ANZEIGE]
    eintraege = list(_eigene(request.user, request.mandant, liste))
    for e in eintraege:
        e.aktiv = sorted(parse_qsl(e.parameter, keep_blank_values=True)) == sorted(aktuell)
    return {"filter_liste": liste, "filter_eintraege": eintraege, "filter_parameter": urlencode(aktuell)}


def _ziel(liste: str, parameter: str = "") -> str:
    return reverse(LISTEN[liste]) + (f"?{parameter}" if parameter else "")


@login_required
@require_POST
def filter_speichern(request, liste):
    mandant = mandant_oder_none(request)
    if liste not in LISTEN or mandant is None:
        raise Http404
    try:
        eintrag = speichern(request.user, mandant, liste, request.POST.get("name"), request.POST.get("parameter"))
    except ValueError as fehler:
        messages.error(request, str(fehler))
        try:
            return redirect(_ziel(liste, bereinige(request.POST.get("parameter"))))
        except ValueError:
            return redirect(_ziel(liste))
    messages.success(request, f"Filter „{eintrag.name}“ gespeichert.")
    return redirect(_ziel(liste, eintrag.parameter))


@login_required
@require_POST
def filter_aendern(request, liste, filter_id):
    mandant = mandant_oder_none(request)
    if liste not in LISTEN or mandant is None:
        raise Http404
    eintrag = get_object_or_404(_eigene(request.user, mandant, liste), pk=filter_id)
    if request.POST.get("aktion") == "loeschen":
        eintrag.delete()
        messages.success(request, f"Filter „{eintrag.name}“ gelöscht.")
        return redirect(_ziel(liste))
    try:
        umbenennen(eintrag, request.POST.get("name"))
        messages.success(request, "Filter umbenannt.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
        eintrag.refresh_from_db()
    return redirect(_ziel(liste, eintrag.parameter))
