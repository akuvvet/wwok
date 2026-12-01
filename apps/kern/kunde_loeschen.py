"""Einen Kunden ganz entfernen, samt seinen Belegen (Auftrag des Nutzers 01.12.2026: Shop-Kunde und seine Bestellung löschen).

Gelöscht werden der Kunde mit Ansprechpartnern, Anschriften, Mandantendaten und Kundenpreisen sowie alle seine Belege mit allem,
was nur an ihnen hängt (Positionen, Vorgänge, Zahlungen, Lagerbewegungen, Mailprotokoll, Versand). Verweise anderer Daten auf
gelöschte Zeilen werden geleert (SET_NULL). Shop-Bestellungen bleiben als Merker ohne Beleg stehen, sonst würde der nächste
Abgleich die Bestellung erneut importieren.

Nicht gelöscht wird, was steuerlich festgeschrieben ist oder in andere Vorgänge reicht: Rechnungen und Gutschriften mit Nummer,
archivierte E-Rechnungen, Mahnungen, Kassenbuch, Lastschriften, Bankumsätze mit Zahlung, Verrechnungen, Abos, Werkstatt, ESD.
Dann bricht der Vorgang mit einer Liste ab, und es wird nichts geändert.
"""
from django.apps import apps
from django.db import connection, models, transaction

from apps.kern.produktivstart import _dateien, label, projektmodelle

# Über PROTECT hinweg mitlöschen: gehört nur zu den Belegen des Kunden
MITLOESCHEN = {"verkauf.Beleg", "verkauf.MailVersand", "finanzen.Zahlung", "lager.Lagerbewegung"}
# Verweis leeren statt löschen, obwohl PROTECT: der Datensatz bleibt als Merker
LEEREN = {("shop.ShopBestellung", "beleg")}
# Rechnungen und Gutschriften mit Nummer sind festgeschrieben (GoBD)
FESTE_ARTEN = {"RE", "GS"}


def kunden_finden(suche: str):
    Kunde = apps.get_model("stammdaten", "Kunde")
    suche = suche.strip()
    if not suche:
        return Kunde.objects.none()
    treffer = Kunde.objects.filter(nummer=suche)
    if treffer.exists():
        return treffer
    worte = suche.split()
    qs = Kunde.objects.all()
    for wort in worte:
        qs = qs.filter(models.Q(name1__icontains=wort) | models.Q(name2__icontains=wort) | models.Q(email__icontains=wort)
                       | models.Q(ansprechpartner__vorname__icontains=wort) | models.Q(ansprechpartner__nachname__icontains=wort))
    return qs.distinct().order_by("nummer")


def umfang(kunde) -> dict:
    """Ermittelt alles, was mit dem Kunden verschwindet: {"loeschen": {label: set(pk)}, "leeren": [(modell, feld, set(pk))],
    "hindernisse": [Text]}."""
    Beleg = apps.get_model("verkauf", "Beleg")
    belege = Beleg.objects.filter(kunde=kunde)
    loeschen = {"stammdaten.Kunde": {kunde.pk}, "verkauf.Beleg": set(belege.values_list("pk", flat=True))}
    hindernisse = [f"{b.get_art_display()} {b.nummer} ist festgeschrieben (GoBD) und wird nicht gelöscht"
                   for b in belege.filter(art__in=FESTE_ARTEN).exclude(nummer="")]
    return sammeln(loeschen, hindernisse, MITLOESCHEN, LEEREN)


def sammeln(loeschen: dict, hindernisse: list, mitloeschen: set, leeren_regeln: set) -> dict:
    """Folgt allen Verweisen auf die zu löschenden Zeilen: CASCADE und ``mitloeschen`` werden mitgelöscht, SET_NULL und
    ``leeren_regeln`` geleert, jeder andere geschützte Verweis ist ein Hindernis."""
    nach_name = {label(m): m for m in projektmodelle()}
    verweise = [(m, f) for m in projektmodelle() for f in m._meta.fields
                if f.is_relation and f.related_model is not None and label(f.related_model) in nach_name]
    leeren = {}
    geaendert = True
    while geaendert:
        geaendert = False
        for modell, feld in verweise:
            ziel = loeschen.get(label(feld.related_model))
            if not ziel:
                continue
            name = label(modell)
            vorhanden = loeschen.get(name, set())
            pks = set(modell.objects.filter(**{f"{feld.name}__in": ziel}).values_list("pk", flat=True)) - vorhanden
            if not pks:
                continue
            regel = feld.remote_field.on_delete
            if (name, feld.name) in leeren_regeln or regel in (models.SET_NULL,):
                leeren.setdefault((name, feld.name), set()).update(pks)
            elif regel is models.CASCADE or name in mitloeschen:
                loeschen.setdefault(name, set()).update(pks)
                geaendert = True
            else:
                text = f"{len(pks)} × {modell._meta.verbose_name_plural} ({feld.verbose_name}) verweisen darauf"
                if text not in hindernisse:
                    hindernisse.append(text)
    # Zeilen, die ohnehin gelöscht werden, muss niemand leeren
    leeren_liste = [(nach_name[name], feld, pks - loeschen.get(name, set())) for (name, feld), pks in sorted(leeren.items())]
    return {"loeschen": loeschen, "leeren": [(m, f, p) for m, f, p in leeren_liste if p], "hindernisse": hindernisse}


def zusammenfassung(kunde, u: dict) -> list:
    """Lesbare Zeilen für die Vorschau."""
    nach_name = {label(m): m for m in projektmodelle()}
    Beleg = apps.get_model("verkauf", "Beleg")
    zeilen = [f"Kunde {kunde.nummer}: {kunde.name1} {kunde.name2}".rstrip()]
    for b in Beleg.objects.filter(pk__in=u["loeschen"]["verkauf.Beleg"]).order_by("pk"):
        zeilen.append(f"  Beleg {b.get_art_display()} {b.nummer or '(ohne Nummer)'} [{b.mandant}] vom {b.belegdatum:%d.%m.%Y}, "
                      f"{b.summe_brutto} € brutto, Referenz {b.referenz or '-'}")
    zeilen.append("Wird gelöscht:")
    for name, pks in sorted(u["loeschen"].items()):
        if pks:
            zeilen.append(f"  {nach_name[name]._meta.verbose_name_plural}: {len(pks)}")
    if u["loeschen"].get("lager.Lagerbewegung"):
        zeilen.append("  Hinweis: Mit den Lagerbewegungen ändert sich der berechnete Bestand der Artikel.")
    if u["leeren"]:
        zeilen.append("Bleibt, Verweis wird geleert:")
        for modell, feld, pks in u["leeren"]:
            zeilen.append(f"  {modell._meta.verbose_name_plural} ({modell._meta.get_field(feld).verbose_name}): {len(pks)}")
    return zeilen


def ausfuehren(kunde, bestaetigung: str) -> dict:
    """Löscht in einer Transaktion. Fremdschlüssel werden kurz nicht geprüft (Zahlungen und Belege sind über PROTECT und eigene
    Sperren geschützt), am Ende aber vollständig kontrolliert: bleibt ein Verweis ins Leere, wird alles zurückgerollt."""
    if bestaetigung != kunde.nummer:
        raise ValueError(f"Zum Löschen bitte die Kundennummer {kunde.nummer} als Bestätigung angeben.")
    return loeschen_ausfuehren(umfang(kunde))


def loeschen_ausfuehren(u: dict) -> dict:
    """Führt ein Ergebnis von ``sammeln`` aus; mit Hindernissen wird nichts geändert."""
    if u["hindernisse"]:
        raise ValueError("Nicht gelöscht: " + "; ".join(u["hindernisse"]))
    nach_name = {label(m): m for m in projektmodelle()}
    geloescht, dateien = {}, []
    with connection.constraint_checks_disabled():
        with transaction.atomic():
            for modell, feld, pks in u["leeren"]:
                modell.objects.filter(pk__in=pks).update(**{feld: None})
            for name, pks in u["loeschen"].items():
                modell = nach_name[name]
                qs = modell.objects.filter(pk__in=pks)
                for m2m in modell._meta.many_to_many:
                    durch = m2m.remote_field.through
                    if durch._meta.auto_created:
                        durch.objects.filter(**{f"{m2m.m2m_field_name()}__in": pks})._raw_delete(durch.objects.db)
                dateien += _dateien(modell, qs)
                geloescht[name] = qs._raw_delete(qs.db)
            tabellen = [m._meta.db_table for m in projektmodelle()] + \
                       [f.remote_field.through._meta.db_table for m in projektmodelle() for f in m._meta.many_to_many]
            connection.check_constraints(table_names=tabellen)
    for speicher, name in dateien:
        try:
            speicher.delete(name)
        except OSError:
            pass
    return geloescht
