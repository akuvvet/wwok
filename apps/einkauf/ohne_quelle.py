"""Online-Artikel ohne Lieferantenquelle abschalten (Entscheidung des Nutzers 06.12.2026).

Anlass: Über den Shop wurden Artikel verkauft, die kein Lieferant mehr führt (kein Bestand, kein aktueller EK).
Regel: Ein eigener Artikel (Typ A) bleibt nur online, wenn mindestens ein Lieferant ihn in seiner Preisliste führt – auch mit
Bestand 0. Gezählt wird die Verknüpfung der Preislistenzeile mit dem Artikel oder dieselbe Herstellernummer in einer Preisliste.
Führt ihn keiner, wird „online“ entfernt und „nicht aktiv“ gesetzt; der Shopabgleich setzt das Produkt dann inaktiv.
Ausnahmen: Haken „ohne Lieferantenupdate“ (z. B. Windows, Office, Server-Lizenzen) und Artikel mit eigenem Lagerbestand (die Ware ist da).
Gruppenartikel (G) gehen offline (nicht „nicht aktiv“), wenn eine Komponente kein Lieferant mehr führt oder sie „nicht aktiv“ ist.
Automatisch nur nach dem Preislistenabruf und nur, wenn alle aktiven Preislisten aktuell und vollständig übernommen sind;
mehr als AUTO_HOECHSTENS auf einmal schaltet nur der Befehl `artikel_ohne_lieferant --ausfuehren` ab.
"""
from datetime import timedelta

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

AUTO_HOECHSTENS = 100
HOECHSTALTER = timedelta(days=3)


def _gelistet_und_bestand():
    """(Herstellernummern in allen Preislisten klein geschrieben, IDs der Artikel mit eigenem Bestand in irgendeinem Mandanten)."""
    from apps.lager.models import Lagerbewegung
    from apps.stammdaten.models import Preislistenartikel
    hnr_gelistet = {h.strip().lower() for h in Preislistenartikel.objects.exclude(herstellernummer="")
                    .values_list("herstellernummer", flat=True).iterator(chunk_size=5000)}
    mit_bestand = set(Lagerbewegung.objects.values("mandant", "artikel").annotate(s=Sum("menge")).filter(s__gt=0)
                      .values_list("artikel", flat=True))
    return hnr_gelistet, mit_bestand


def _ohne_quelle(qs, hnr_gelistet, mit_bestand):
    """Artikel A aus qs, die kein Lieferant führt: ohne Haken „ohne Lieferantenupdate“, ohne eigenen Bestand, keine
    verknüpfte Preislistenzeile und ihre Herstellernummer in keiner Preisliste."""
    qs = qs.filter(typ="A", ohne_lieferantenupdate=False).exclude(preislisteneintraege__isnull=False).exclude(pk__in=mit_bestand)
    return [a for a in qs if (a.herstellernummer or "").strip().lower() not in hnr_gelistet]


def kandidaten():
    """Online-Artikel (A), die abgeschaltet würden (ohne Prüfung der Preislisten-Aktualität)."""
    from apps.stammdaten.models import Artikel
    hnr_gelistet, mit_bestand = _gelistet_und_bestand()
    return _ohne_quelle(Artikel.objects.filter(online=True, nicht_aktiv=False).order_by("nummer"), hnr_gelistet, mit_bestand)


def gruppen_kandidaten(schon_ohne=()):
    """Online-Gruppenartikel (G) mit einer Komponente, die kein Lieferant mehr führt oder „nicht aktiv“ ist
    (Entscheidung des Nutzers 06.12.2026): [(Gruppe, [Komponente, …])]. schon_ohne: Artikel, die gerade selbst abgeschaltet werden."""
    from apps.stammdaten.models import Artikel, GruppenKomponente
    gruppen = {g.pk: g for g in Artikel.objects.filter(typ="G", online=True, nicht_aktiv=False, ohne_lieferantenupdate=False)}
    if not gruppen:
        return []
    verbindungen = list(GruppenKomponente.objects.filter(gruppe_id__in=gruppen, komponente__isnull=False).select_related("komponente"))
    komponenten = {v.komponente_id: v.komponente for v in verbindungen}
    hnr_gelistet, mit_bestand = _gelistet_und_bestand()
    schlecht = {a.pk for a in _ohne_quelle(Artikel.objects.filter(pk__in=komponenten), hnr_gelistet, mit_bestand)}
    schlecht |= {pk for pk, k in komponenten.items() if k.nicht_aktiv} | {a.pk for a in schon_ohne}
    betroffen = {}
    for v in verbindungen:
        if v.komponente_id in schlecht:
            betroffen.setdefault(v.gruppe_id, []).append(komponenten[v.komponente_id])
    return [(gruppen[pk], betroffen[pk]) for pk in sorted(betroffen, key=lambda pk: gruppen[pk].nummer)]


def preislisten_aktuell(jetzt=None):
    """(True, "") wenn jede aktive Preisliste in den letzten 3 Tagen vollständig übernommen wurde, sonst (False, Grund)."""
    from .models import Preislistenprofil
    jetzt = jetzt or timezone.now()
    profile = list(Preislistenprofil.objects.filter(aktiv=True).select_related("lieferant"))
    if not profile:
        return False, "keine aktive Preisliste"
    for p in profile:
        letzter = p.importe.order_by("-zeitpunkt").first()
        if letzter is None or letzter.zeitpunkt < jetzt - HOECHSTALTER:
            return False, f"Preisliste {p.name} ist älter als 3 Tage"
        if letzter.status != "uebernommen" or "ACHTUNG" in (letzter.meldung or ""):
            return False, f"Preisliste {p.name} wurde zuletzt nicht vollständig übernommen"
    return True, ""


def meldenswert(qs):
    """Von WaWOK abgeschaltete Artikel, die noch gemeldet werden (Liste „Ohne Lieferant“, Info-Symbol, Zähler). Ein „nicht aktiver“
    A-Artikel ist erledigt, solange er in keinem aktiven Gruppenartikel steckt (Entscheidung des Nutzers 08.12.2026);
    steckt er in einer Gruppe, bleibt er gemeldet, weil die Komponente zu tauschen ist."""
    from django.db.models import Q

    from apps.stammdaten.models import GruppenKomponente
    in_gruppe = GruppenKomponente.objects.filter(gruppe__nicht_aktiv=False, komponente__isnull=False).values("komponente_id")
    return qs.exclude(Q(typ="A", nicht_aktiv=True) & ~Q(pk__in=in_gruppe))


def in_aktiver_gruppe(artikel) -> bool:
    return bool(artikel.pk) and artikel.in_gruppen.filter(gruppe__nicht_aktiv=False).exists()


GRUND_KEIN_LIEFERANT ="Kein Lieferant führt den Artikel (Herstellernummer in keiner Preisliste)."


def gruppen_grund(komponenten) -> str:
    teile = [f"{k.nummer} {k.bezeichnung[:40]}" + (" (nicht aktiv)" if k.nicht_aktiv else " (kein Lieferant)") for k in komponenten]
    return ("Komponente tauschen: " + "; ".join(teile))[:200]


@transaction.atomic
def abschalten(artikel, gruende=None) -> int:
    """Nimmt „online“ weg und setzt „nicht aktiv“; einzeln gespeichert, damit das Änderungsprotokoll jeden Artikel festhält.
    gruende: {Artikel-ID: Text} – steht in der Liste „Ohne Lieferant“ und im Info-Symbol der Kopfzeile."""
    jetzt, gruende = timezone.now(), gruende or {}
    for a in artikel:  # der Merker lässt den Shopabgleich sie ohne die 50er-Grenze deaktivieren (Entscheidung 06.12.2026)
        a.online, a.ohne_lieferant_offline_am = False, jetzt
        a.ohne_lieferant_grund = gruende.get(a.pk) or GRUND_KEIN_LIEFERANT
        if a.typ != "G":  # Gruppenartikel nur offline: nach dem Tausch der Komponente wieder online stellen
            a.nicht_aktiv = True
        a.save(update_fields=["online", "nicht_aktiv", "ohne_lieferant_offline_am", "ohne_lieferant_grund"])
    return len(artikel)


def alles_abschalten(liste, gruppen) -> int:
    return abschalten(liste + [g for g, _ in gruppen], {g.pk: gruppen_grund(ks) for g, ks in gruppen})


def automatisch() -> str:
    """Lauf nach dem Preislistenabruf. Gibt eine Meldung zurück (leer, wenn nichts zu tun war)."""
    ok, grund = preislisten_aktuell()
    if not ok:
        return f"Artikel ohne Lieferant: nicht geprüft ({grund})."
    liste = kandidaten()
    gruppen = gruppen_kandidaten(liste)
    if not liste and not gruppen:
        return ""
    if len(liste) + len(gruppen) > AUTO_HOECHSTENS:
        return (f"Artikel ohne Lieferant: {len(liste) + len(gruppen)} Artikel betroffen, mehr als {AUTO_HOECHSTENS} – nichts abgeschaltet. "
                "Bitte unter Artikel & Bestand → „Ohne Lieferant“ bzw. mit „manage.py artikel_ohne_lieferant“ prüfen.")
    alles_abschalten(liste, gruppen)
    teile = []
    if liste:
        teile.append(f"Artikel ohne Lieferant abgeschaltet: {', '.join(a.nummer for a in liste)}")
    if gruppen:
        teile.append("Gruppenartikel offline: " + "; ".join(f"{g.nummer} (wegen {', '.join(k.nummer for k in ks)})" for g, ks in gruppen))
    return " · ".join(teile)
