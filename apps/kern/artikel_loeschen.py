"""Artikel spurlos löschen (Auftrag des Nutzers 01.12.2026): Artikel mit Mandantendaten, Bildern, Lieferantenzuordnungen,
Kundenpreisen, Shop-Zuordnung, Preisprüfungen sowie Lagerbewegungen, Seriennummern und ESD-Keys ohne Beleg.

Nicht gelöscht wird ein Artikel, der in Belegen, Abos, Lieferantenbestellungen, Wareneingängen, Rücksendungen, RMA, Werkstatt
oder als Komponente eines Gruppenartikels steht: Dann bricht der Vorgang ab und nennt die Stellen, es wird nichts geändert.
Im Shop bleibt das Produkt bestehen; es muss dort selbst gelöscht werden.
"""
from django.apps import apps

from apps.kern.kunde_loeschen import loeschen_ausfuehren, sammeln

MITLOESCHEN = {"stammdaten.Artikel", "lager.Lagerbewegung", "lager.Seriennummer", "esd.ESDKey"}

# Verwendungen, die das Löschen verhindern, mit lesbarer Angabe der Stelle
VERWENDUNG = [
    ("verkauf.Position", "beleg__nummer", "Beleg"),
    ("verkauf.AboPosition", "abo__pk", "Abo"),
    ("einkauf.BestellPosition", "bestellung__nummer", "Lieferantenbestellung"),
    ("einkauf.WareneingangPosition", "wareneingang__nummer", "Wareneingang"),
    ("einkauf.RuecksendungPosition", "ruecksendung__nummer", "Rücksendung"),
    ("einkauf.Rma", "nummer", "RMA"),
    ("werkstatt.ReparaturPosition", "reparatur__pk", "Werkstatt"),
    ("lager.Reparaturbewegung", "pk", "Reparaturbestand"),
]


def umfang(artikel_liste) -> dict:
    pks = {a.pk for a in artikel_liste}
    u = sammeln({"stammdaten.Artikel": set(pks)}, [], MITLOESCHEN, set())
    genau = []
    for modell_name, feld, text in VERWENDUNG:
        modell = apps.get_model(modell_name)
        for nummer, stelle in modell.objects.filter(artikel_id__in=pks).values_list("artikel__nummer", feld).distinct()[:20]:
            genau.append(f"Artikel {nummer} steht in {text} {stelle or '(ohne Nummer)'}")
    Komponente = apps.get_model("stammdaten", "GruppenKomponente")
    for nummer, gruppe in Komponente.objects.filter(komponente_id__in=pks).exclude(gruppe_id__in=pks) \
            .values_list("komponente__nummer", "gruppe__nummer").distinct()[:20]:
        genau.append(f"Artikel {nummer} ist Komponente des Gruppenartikels {gruppe}")
    if u["hindernisse"]:
        u["hindernisse"] = genau or u["hindernisse"]
    return u


def zusammenfassung(artikel_liste, u: dict) -> list:
    from apps.kern.produktivstart import label, projektmodelle
    nach_name = {label(m): m for m in projektmodelle()}
    zeilen = [f"Artikel {a.nummer}: {a.bezeichnung}" for a in artikel_liste]
    zeilen.append("Wird gelöscht:")
    for name, pks in sorted(u["loeschen"].items()):
        if pks:
            zeilen.append(f"  {nach_name[name]._meta.verbose_name_plural}: {len(pks)}")
    if u["loeschen"].get("lager.Lagerbewegung"):
        zeilen.append("  Hinweis: Mit den Lagerbewegungen verschwindet auch der Bestand dieser Artikel.")
    if u["loeschen"].get("shop.ShopArtikel"):
        zeilen.append("  Hinweis: Im Shop bleibt das Produkt bestehen – bitte dort selbst löschen.")
    if u["leeren"]:
        zeilen.append("Bleibt, Verweis wird geleert:")
        for modell, feld, pks in u["leeren"]:
            zeilen.append(f"  {modell._meta.verbose_name_plural} ({modell._meta.get_field(feld).verbose_name}): {len(pks)}")
    return zeilen


def ausfuehren(artikel_liste, bestaetigung: str) -> dict:
    soll = ",".join(sorted(a.nummer for a in artikel_liste))
    if bestaetigung.replace(" ", "") != soll and bestaetigung != "JA":
        raise ValueError("Zum Löschen bitte --bestaetigung JA angeben.")
    return loeschen_ausfuehren(umfang(artikel_liste))
