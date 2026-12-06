"""Online-Artikel ohne Lieferantenquelle abschalten (Entscheidung des Nutzers 06.12.2026).

Anlass: Über den Shop wurden Artikel verkauft, die kein Lieferant mehr führt (kein Bestand, kein aktueller EK).
Regel: Ein eigener Artikel (Typ A) bleibt nur online, wenn mindestens ein Lieferant ihn in seiner Preisliste führt – auch mit
Bestand 0. Gezählt wird die Verknüpfung der Preislistenzeile mit dem Artikel oder dieselbe Herstellernummer in einer Preisliste.
Führt ihn keiner, wird „online“ entfernt und „nicht aktiv“ gesetzt; der Shopabgleich setzt das Produkt dann inaktiv.
Ausnahmen: Haken „ohne Lieferantenupdate“ (z. B. Windows, Office, Server-Lizenzen) und Artikel mit eigenem Lagerbestand (die Ware ist da).
Automatisch nur nach dem Preislistenabruf und nur, wenn alle aktiven Preislisten aktuell und vollständig übernommen sind;
mehr als AUTO_HOECHSTENS auf einmal schaltet nur der Befehl `artikel_ohne_lieferant --ausfuehren` ab.
"""
from datetime import timedelta

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

AUTO_HOECHSTENS = 100
HOECHSTALTER = timedelta(days=3)


def kandidaten():
    """Artikel, die abgeschaltet würden (ohne Prüfung der Preislisten-Aktualität)."""
    from apps.lager.models import Lagerbewegung
    from apps.stammdaten.models import Artikel, Preislistenartikel
    hnr_gelistet = {h.strip().lower() for h in Preislistenartikel.objects.exclude(herstellernummer="")
                    .values_list("herstellernummer", flat=True).iterator(chunk_size=5000)}
    mit_bestand = set(Lagerbewegung.objects.values("mandant", "artikel").annotate(s=Sum("menge")).filter(s__gt=0)
                      .values_list("artikel", flat=True))
    qs = Artikel.objects.filter(typ="A", online=True, nicht_aktiv=False, ohne_lieferantenupdate=False) \
        .exclude(preislisteneintraege__isnull=False).exclude(pk__in=mit_bestand).order_by("nummer")
    return [a for a in qs if (a.herstellernummer or "").strip().lower() not in hnr_gelistet]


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


@transaction.atomic
def abschalten(artikel) -> int:
    """Nimmt „online“ weg und setzt „nicht aktiv“; einzeln gespeichert, damit das Änderungsprotokoll jeden Artikel festhält."""
    jetzt = timezone.now()
    for a in artikel:  # der Merker lässt den Shopabgleich sie ohne die 50er-Grenze deaktivieren (Entscheidung 06.12.2026)
        a.online, a.nicht_aktiv, a.ohne_lieferant_offline_am = False, True, jetzt
        a.save(update_fields=["online", "nicht_aktiv", "ohne_lieferant_offline_am"])
    return len(artikel)


def automatisch() -> str:
    """Lauf nach dem Preislistenabruf. Gibt eine Meldung zurück (leer, wenn nichts zu tun war)."""
    ok, grund = preislisten_aktuell()
    if not ok:
        return f"Artikel ohne Lieferant: nicht geprüft ({grund})."
    liste = kandidaten()
    if not liste:
        return ""
    if len(liste) > AUTO_HOECHSTENS:
        return (f"Artikel ohne Lieferant: {len(liste)} Artikel betroffen, mehr als {AUTO_HOECHSTENS} – nichts abgeschaltet. "
                "Bitte mit „manage.py artikel_ohne_lieferant“ prüfen.")
    abschalten(liste)
    return f"Artikel ohne Lieferant abgeschaltet: {', '.join(a.nummer for a in liste)}"
