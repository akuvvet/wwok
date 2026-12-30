"""Zeilen eines Kunden- oder Lieferantenimports zu Partnern zusammenfassen (Entscheidung des Nutzers 01.12.2026).

- Gleiche Nummer: ein Partner, jede Zeile ein Ansprechpartner. Die Nummer gewinnt: verschiedene Nummern bleiben verschiedene
  Partner, auch bei gleichem Namen.
- Zeilen ohne Nummer werden über den Firmennamen zusammengefasst (Groß-/Kleinschreibung und Leerzeichen egal). Steht derselbe
  Name in der Datei mit genau einer Nummer, gehören sie zu dieser; mit mehreren Nummern ist es ein Fehler. Sonst zählt ein
  vorhandener Partner mit diesem Namen; ohne ihn wird ein neuer Partner mit der nächsten freien Nummer angelegt.
- Ohne Firmennamen (Privatkunde) wird nie über den Namen zusammengefasst: jede Zeile ohne Nummer ist ein eigener neuer Partner.
"""
from collections import OrderedDict


def name_schluessel(name: str) -> str:
    return " ".join(name.split()).lower()


def gruppieren(eintraege, nummer_von, firma_von, modell, fehler, nummernwort="Kundennummern") -> list:
    """eintraege: [(zeilennummer, zelle)]. Gibt [(nummer oder None für „neu vergeben“, [eintraege])] zurück; Fehler werden an
    die Liste fehler angehängt und die betroffenen Zeilen ausgelassen."""
    nach_nummer, ohne_nummer = OrderedDict(), []
    for eintrag in eintraege:
        nummer = nummer_von(eintrag)
        if nummer:
            nach_nummer.setdefault(nummer.lower(), [nummer, []])[1].append(eintrag)
        else:
            ohne_nummer.append(eintrag)
    # Firmenname → Nummern in der Datei
    nummern_je_name = {}
    for nummer, zeilen in nach_nummer.values():
        for eintrag in zeilen:
            firma = name_schluessel(firma_von(eintrag))
            if firma:
                nummern_je_name.setdefault(firma, OrderedDict())[nummer.lower()] = nummer
    neue, einzelne = OrderedDict(), []
    for eintrag in ohne_nummer:
        firma = firma_von(eintrag)
        schluessel = name_schluessel(firma)
        if not schluessel:
            einzelne.append(eintrag)  # Privatkunde ohne Nummer: eigener neuer Partner
            continue
        nummern = list(nummern_je_name.get(schluessel, {}).values())
        if len(nummern) > 1:
            fehler.append(f"Zeile {eintrag[0]}: „{firma}“ steht mit mehreren {nummernwort} in der Datei "
                          f"({', '.join(nummern)}) – bitte die Nummer angeben.")
            continue
        if nummern:
            nach_nummer[nummern[0].lower()][1].append(eintrag)
            continue
        if schluessel not in neue:
            vorhanden = list(modell.objects.filter(name1__iexact=" ".join(firma.split())).values_list("nummer", flat=True)[:3])
            if len(vorhanden) > 1:
                fehler.append(f"Zeile {eintrag[0]}: „{firma}“ gibt es in WaWOK mehrfach ({', '.join(vorhanden)}) – bitte die "
                              f"Nummer angeben.")
                neue[schluessel] = None
                continue
            neue[schluessel] = [vorhanden[0] if vorhanden else None, []]
        if neue[schluessel] is None:
            continue
        neue[schluessel][1].append(eintrag)
    gruppen = [(nummer, zeilen) for nummer, zeilen in nach_nummer.values()]
    for nummer, zeilen in (wert for wert in neue.values() if wert is not None):
        if nummer and nummer.lower() in nach_nummer:  # vorhandener Partner steht auch mit Nummer in der Datei
            next(z for n, z in gruppen if n.lower() == nummer.lower()).extend(zeilen)
        else:
            gruppen.append((nummer, zeilen))
    gruppen += [(None, [eintrag]) for eintrag in einzelne]
    return gruppen
