"""„Zuletzt geöffnet“ für die Schnellbedienung (Auftrag 24.12.2026): Belege, Kunden, Lieferanten und Artikel, je Benutzer und
Mandant, neueste zuerst, ohne Dubletten.

Gemerkt wird in einer Zeile je Benutzer und Mandant: je geöffneter Seite immer genau zwei Abfragen (lesen, schreiben) – auch
beim ersten Mal, damit die Abfragezahl einer Seite gleich bleibt. Die Titel werden erst beim Öffnen der Palette geladen; Gelöschtes und Anonymisiertes fällt dabei weg."""
import logging

from django.db import DatabaseError
from django.urls import reverse
from django.utils import timezone

from apps.stammdaten.models import Artikel, Kunde, Lieferant
from apps.verkauf.models import Beleg

from .models import Zuletzt

logger = logging.getLogger(__name__)

ANZAHL = 10
# Ansicht -> (Art, Name des Parameters in der Adresse)
ANSICHTEN = {
    "verkauf:beleg": ("beleg", "beleg_id"),
    "verkauf:kunde": ("kunde", "kunde_id"),
    "einkauf:lieferant": ("lieferant", "lieferant_id"),
    "lager:artikel": ("artikel", "artikel_id"),
}


def merken(benutzer, mandant, art: str, pk: int):
    zeile = Zuletzt.objects.filter(benutzer=benutzer, mandant=mandant).first()
    eintrag = [art, int(pk)]
    if zeile is None:  # ein zweiter Tab war schneller: dann bleibt dessen Zeile
        Zuletzt.objects.bulk_create([Zuletzt(benutzer=benutzer, mandant=mandant, eintraege=[eintrag])], ignore_conflicts=True)
    else:
        eintraege = [eintrag] + [e for e in zeile.eintraege if e != eintrag][:ANZAHL - 1]
        Zuletzt.objects.filter(pk=zeile.pk).update(eintraege=eintraege, geaendert_am=timezone.now())


def treffer(benutzer, mandant) -> list:
    """Einträge für die Palette; höchstens eine Abfrage je Art."""
    zeile = Zuletzt.objects.filter(benutzer=benutzer, mandant=mandant).first()
    if zeile is None:
        return []
    ids = {}
    for art, pk in zeile.eintraege:
        ids.setdefault(art, []).append(pk)
    gefunden = {}

    def dazu(art, pk, titel, zusatz, ziel):
        gefunden[art, pk] = {"gruppe": "Zuletzt geöffnet", "titel": titel, "zusatz": zusatz, "url": reverse(ziel, args=[pk])}

    if "beleg" in ids:
        for b in Beleg.objects.filter(mandant=mandant, pk__in=ids["beleg"]).select_related("kunde"):
            art = b.get_art_display()
            kunde = "" if b.kunde.anonymisiert else b.kunde.name1
            dazu("beleg", b.pk, b.nummer or f"{art} (ohne Nummer)", " · ".join(t for t in (art, kunde) if t), "verkauf:beleg")
    for art, modell, ziel, name in (("kunde", Kunde, "verkauf:kunde", "Kunde"), ("lieferant", Lieferant, "einkauf:lieferant", "Lieferant")):
        if art in ids:
            for p in modell.objects.filter(pk__in=ids[art], anonymisiert=False).values("pk", "nummer", "name1"):
                dazu(art, p["pk"], f"{p['nummer']} – {p['name1']}", name, ziel)
    if "artikel" in ids:
        for a in Artikel.objects.filter(pk__in=ids["artikel"]).values("pk", "nummer", "bezeichnung"):
            dazu("artikel", a["pk"], f"{a['nummer']} – {a['bezeichnung']}", "Artikel", "lager:artikel")
    return [gefunden[art, pk] for art, pk in zeile.eintraege if (art, pk) in gefunden]


class ZuletztMiddleware:
    """Merkt erfolgreich geöffnete Detailseiten, ohne die Views selbst zu ändern."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        antwort = self.get_response(request)
        ansicht = getattr(request, "resolver_match", None)
        ziel = ANSICHTEN.get(ansicht.view_name) if ansicht else None
        mandant = getattr(request, "mandant", None)
        if ziel and mandant and request.method == "GET" and antwort.status_code == 200 and request.user.is_authenticated:
            try:
                merken(request.user, mandant, ziel[0], ansicht.kwargs[ziel[1]])
            except DatabaseError:  # Komfortfunktion: die fertige Seite geht trotzdem raus
                logger.exception("„Zuletzt geöffnet“ nicht gespeichert")
        return antwort
