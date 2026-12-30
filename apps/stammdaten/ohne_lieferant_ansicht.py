"""Liste „Ohne Lieferant“ (Knopf in Artikel & Bestand, Entscheidung des Nutzers 06.12.2026): was WaWOK wegen „kein Lieferant“
offline genommen hat (bei Gruppenartikeln mit der Komponente, die zu tauschen ist) und was beim nächsten Lauf offline ginge.
Regel und Abschalten: apps/einkauf/ohne_quelle.py."""
from django.shortcuts import render

from apps.einkauf import ohne_quelle
from apps.verkauf.views import mit_mandant

from .models import Artikel


@mit_mandant
def ohne_lieferant_liste(request):
    abgeschaltet = list(ohne_quelle.meldenswert(Artikel.objects.filter(ohne_lieferant_offline_am__isnull=False, online=False))
                        .order_by("typ", "nummer"))
    gruppen_ids = [a.pk for a in abgeschaltet if a.typ == "G"]
    grund = {}  # Gruppenartikel -> heute noch problematische Komponenten (leer: wieder online stellbar)
    if gruppen_ids:
        hnr, bestand = ohne_quelle._gelistet_und_bestand()
        from .models import GruppenKomponente
        verbindungen = list(GruppenKomponente.objects.filter(gruppe_id__in=gruppen_ids, komponente__isnull=False).select_related("komponente"))
        komponenten = {v.komponente_id: v.komponente for v in verbindungen}
        schlecht = {a.pk for a in ohne_quelle._ohne_quelle(Artikel.objects.filter(pk__in=komponenten), hnr, bestand)}
        schlecht |= {pk for pk, k in komponenten.items() if k.nicht_aktiv}
        for v in verbindungen:
            grund.setdefault(v.gruppe_id, [])
            if v.komponente_id in schlecht:
                grund[v.gruppe_id].append(komponenten[v.komponente_id])
    zeilen = [(a, grund.get(a.pk)) for a in abgeschaltet]
    kandidaten = ohne_quelle.kandidaten()
    gruppen_kandidaten = ohne_quelle.gruppen_kandidaten(kandidaten)
    return render(request, "stammdaten/ohne_lieferant.html", {
        "zeilen": zeilen, "kandidaten": kandidaten, "gruppen_kandidaten": gruppen_kandidaten,
        "anzahl_kandidaten": len(kandidaten) + len(gruppen_kandidaten),
        "aktuell": ohne_quelle.preislisten_aktuell()})
