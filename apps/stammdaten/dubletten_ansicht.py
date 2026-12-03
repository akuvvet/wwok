"""Liste der Artikel-Dubletten (Knopf in Artikel & Bestand), siehe apps/stammdaten/dubletten.py."""
from django.db.models import Sum
from django.shortcuts import render

from apps.lager.models import Lagerbewegung
from apps.verkauf.views import mit_mandant

from . import dubletten


@mit_mandant
def dubletten_liste(request):
    gruppen = dubletten.gruppen()
    pks = [a.pk for g in gruppen for a in g]
    bestand = {z["artikel"]: z["s"] for z in Lagerbewegung.objects.filter(mandant=request.mandant, artikel__in=pks)
               .values("artikel").annotate(s=Sum("menge"))}
    zeilen = [[(a, bestand.get(a.pk) or 0, i == 0) for i, a in enumerate(g)] for g in gruppen]
    return render(request, "stammdaten/dubletten.html", {"gruppen": zeilen})
