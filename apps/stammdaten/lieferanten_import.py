"""Lieferanten aus CSV oder Excel in der Verwaltung importieren (Wunsch des Nutzers 01.12.2026).

Eine Zeile je Lieferant. Lieferanten gelten für beide Mandanten; nur unsere Kundennummer beim Lieferanten ist je Mandant
verschieden und steht in eigenen Spalten „Kundennummer <Kurzname des Mandanten>“, z. B. „Kundennummer OKAY“ und
„Kundennummer ZONE“. Vorhandene Lieferantennummern werden aktualisiert, leere Zellen lassen den alten Wert stehen.
Alles oder nichts: Bei einem Fehler wird nichts importiert.
"""
from django.core.exceptions import ValidationError
from django.db import DataError, IntegrityError, transaction

from apps.einkauf.preislisten import text
from apps.kern.models import Mandant

from .kunden_import import _ganzzahl, _land, adressen
from .leistung_import import ImportFehler, datei_lesen, geld, kopfname
from .models import Lieferant, LieferantMandant, Zahlungsbedingung

SPALTEN = {
    "nummer": ("lieferantennr", "lieferantennummer", "liefnr", "lieferant", "nummer", "nr"),
    "kurzname": ("kurzname", "kurzbezeichnung", "suchname"),
    "name1": ("name1", "name", "firma", "firmenname"),
    "name2": ("name2",),
    "name3": ("name3", "zusatz"),
    "strasse": ("strasse", "straße", "str"),
    "plz": ("plz", "postleitzahl"),
    "ort": ("ort", "stadt"),
    "land": ("land", "landiso", "laenderkennzeichen"),
    "telefon": ("telefon1", "telefon", "tel"),
    "email": ("email", "mail"),
    "webseite": ("webseite", "internet", "homepage", "www", "url"),
    "ust_id": ("umsatzsteuerid", "ustid", "ustidnr"),
    "zahlungsbedingung": ("zb1", "zb", "zahlungsbedingung"),
    "iban": ("iban",),
    "bic": ("swift", "bic"),
    "bank": ("bank", "bankname"),
    "kontoinhaber": ("kontoinhaber",),
    "mindestbestellwert": ("mindestbestellwert", "mindestbestellwertnetto"),
    "versandkosten": ("versandkosten", "versandkostennetto", "fracht"),
    "versandkostenfrei_ab": ("versandkostenfreiab", "frachtfreiab", "versandkostenfreiabnetto"),
    "lieferzeit_tage": ("lieferzeit", "lieferzeittage"),
    "bemerkung": ("bemerkung",),
    "hinweis": ("hinweis",),
}
TEXTFELDER = ("kurzname", "name1", "name2", "name3", "strasse", "plz", "ort", "telefon", "ust_id", "iban", "bic", "bank",
              "kontoinhaber")
GELDFELDER = ("mindestbestellwert", "versandkosten", "versandkostenfrei_ab")
FELDER = (*TEXTFELDER, *GELDFELDER, "land", "email", "email_weitere", "webseite", "zahlungsbedingung_id", "lieferzeit_tage",
          "hinweis")
KDNR_VORSAETZE = ("kundennummer", "kundennr", "unserekundennummer", "unserekundennr", "kdnr")


def spalten_finden(kopf, mandanten) -> tuple:
    """(Spalten der Felder, {Mandant: Spalte für unsere Kundennummer})."""
    namen = [kopfname(k) for k in kopf]
    spalten = {}
    for feld, moegliche in SPALTEN.items():
        treffer = next((namen.index(n) for n in moegliche if n in namen), None)
        if treffer is not None:
            spalten[feld] = treffer
    kdnr = {}
    for m in mandanten:
        kurz = kopfname(m.kurzname)
        treffer = next((i for i, n in enumerate(namen) for v in KDNR_VORSAETZE if n in (v + kurz, kurz + v)), None)
        if treffer is not None:
            kdnr[m] = treffer
    ohne_mandant = [kopf[i] for i, n in enumerate(namen) if n in KDNR_VORSAETZE]
    if ohne_mandant:
        beispiele = " und ".join(f"„Kundennummer {m.kurzname}“" for m in mandanten) or "„Kundennummer OKAY“"
        raise ImportFehler(f"Spalte „{ohne_mandant[0]}“: Unsere Kundennummer ist je Mandant verschieden. Bitte die Spalte "
                           f"nach dem Mandanten benennen, z. B. {beispiele}.")
    fehlend = [n for n, feld in (("Lieferantennummer", "nummer"), ("Name", "name1")) if feld not in spalten]
    if fehlend:
        raise ImportFehler(f"In der Kopfzeile fehlt: {', '.join(fehlend)}.")
    return spalten, kdnr


def importieren(dateiname: str, inhalt: bytes) -> dict:
    """Gibt {neu, geaendert, gleich} zurück; wirft ImportFehler mit allen fehlerhaften Zeilen."""
    zeilen = datei_lesen(dateiname, inhalt)
    if not zeilen:
        raise ImportFehler("Die Datei ist leer.")
    mandanten = list(Mandant.objects.order_by("kurzname"))
    spalten, kdnr_spalten = spalten_finden(zeilen[0], mandanten)
    zb = {z.nummer: z for z in Zahlungsbedingung.objects.exclude(nummer=None)}

    fehler, gesehen, geplant = [], set(), []
    for nr, zeile in enumerate(zeilen[1:], start=2):
        if not any(text(w) for w in zeile):
            continue

        def zelle(feld, zeile=zeile):
            i = spalten.get(feld)
            return text(zeile[i]) if i is not None and i < len(zeile) and zeile[i] is not None else ""

        nummer = zelle("nummer")
        try:
            if not nummer:
                raise ValueError("Die Lieferantennummer fehlt.")
            if len(nummer) > 20:
                raise ValueError(f"Lieferantennummer {nummer} ist länger als 20 Zeichen.")
            if nummer.lower() in gesehen:
                raise ValueError(f"Lieferantennummer {nummer} steht doppelt in der Datei.")
            gesehen.add(nummer.lower())
            lf = Lieferant.objects.filter(nummer__iexact=nummer).first()
            neu = lf is None
            if neu:
                lf = Lieferant(nummer=nummer)
            vorher = {f: getattr(lf, f) for f in FELDER}
            for feld in TEXTFELDER:
                if zelle(feld):
                    setattr(lf, feld, zelle(feld))
            for feld in GELDFELDER:
                if zelle(feld):
                    setattr(lf, feld, geld(zelle(feld)))
            if lf.iban and not lf.kontoinhaber:
                lf.kontoinhaber = lf.name1
            if zelle("land"):
                lf.land = _land(zelle("land"))
            mails = list(dict.fromkeys(adressen(zelle("email"))))
            if mails:
                lf.email, lf.email_weitere = mails[0], ", ".join(mails[1:])
            if zelle("webseite"):
                web = zelle("webseite")
                lf.webseite = web if web.lower().startswith(("http://", "https://")) else f"https://{web}"
            if zelle("lieferzeit_tage"):
                tage = _ganzzahl(zelle("lieferzeit_tage"), "Lieferzeit")
                if not 0 <= tage <= 999:
                    raise ValueError(f"Lieferzeit ungültig: '{zelle('lieferzeit_tage')}'")
                lf.lieferzeit_tage = tage
            if zelle("zahlungsbedingung") not in ("", "0"):
                zb_nr = _ganzzahl(zelle("zahlungsbedingung"), "Zahlungsbedingung")
                if zb_nr not in zb:
                    raise ValueError(f"Zahlungsbedingung {zb_nr} gibt es nicht (Verwaltung → Zahlungsbedingungen).")
                lf.zahlungsbedingung = zb[zb_nr]
            hinweis = "\n".join(t for t in (zelle("bemerkung"), zelle("hinweis")) if t)
            if hinweis:
                lf.hinweis = hinweis
            if neu and not lf.name1:
                raise ValueError("Der Name fehlt.")
            kdnr = {}
            for m, i in kdnr_spalten.items():
                wert = text(zeile[i]) if i < len(zeile) and zeile[i] is not None else ""
                if len(wert) > 50:
                    raise ValueError(f"Kundennummer {m.kurzname} ist länger als 50 Zeichen.")
                if wert:
                    kdnr[m] = wert
            lf.clean_fields(exclude=["zahlungsbedingung", "anrede", "standard_versandart"])
        except ValueError as e:
            fehler.append(f"Zeile {nr}" + (f" (Lieferant {nummer})" if nummer else "") + f": {e}")
            continue
        except ValidationError as e:
            fehler.append(f"Zeile {nr} (Lieferant {nummer}): " + " ".join(
                f"{Lieferant._meta.get_field(f).verbose_name}: {' '.join(m)}" for f, m in e.message_dict.items()))
            continue
        geaendert = neu or any(getattr(lf, f) != w for f, w in vorher.items())
        geplant.append((lf, neu, geaendert, kdnr))
    if fehler:
        raise ImportFehler("Nichts importiert. Bitte diese Zeilen in der Datei korrigieren:", fehler)

    ergebnis = {"neu": 0, "geaendert": 0, "gleich": 0}
    try:
        with transaction.atomic():
            for lf, neu, geaendert, kdnr in geplant:
                if geaendert:
                    lf.save()
                for m in mandanten:  # Lieferanten gelten für beide Mandanten
                    lm, _ = LieferantMandant.objects.get_or_create(lieferant=lf, mandant=m)
                    if m in kdnr and lm.unsere_kundennummer != kdnr[m]:
                        lm.unsere_kundennummer = kdnr[m]
                        lm.save()
                        geaendert = True
                ergebnis["neu" if neu else "geaendert" if geaendert else "gleich"] += 1
    except (IntegrityError, DataError):
        raise ImportFehler("Nichts importiert: Zwei Lieferantennummern gelten für die Datenbank als gleich. Bitte die Schreibweise prüfen.")
    return ergebnis
