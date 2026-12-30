"""Kunden aus CSV oder Excel (auch .xls aus Mention) in der Verwaltung importieren (Wunsch des Nutzers 01.12.2026).

Wie im Mention-Kundenstamm: je Zeile ein Kontakt, Zeilen mit derselben Kundennummer gehören zu einem Kunden (die kleinste
Lfd.Nr. ist der Hauptkontakt). „Name 1“ ist die Person, „Name 2“ die Firma (leer bei Privatkunden), „Name 3“ ein Zusatz.
Kunden gelten für beide Mandanten: das Kreditlimit wird für jeden Mandanten eingetragen. Vorhandene Kundennummern werden
aktualisiert, leere Zellen lassen den alten Wert stehen. Alles oder nichts: Bei einem Fehler wird nichts importiert.
"""
import re
from datetime import date, datetime
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import DataError, IntegrityError, transaction

from apps.einkauf.preislisten import text
from apps.kern.models import Mandant

from .leistung_import import ImportFehler, datei_lesen, geld, kopfname
from .models import Anrede, Ansprechpartner, Kunde, KundeMandant, Kundenart, Stammnummer, Zahlungsbedingung
from .partner_gruppen import gruppieren

SPALTEN = {
    "nummer": ("kundennr", "kundennummer", "kdnr", "nummer", "nr"),
    "lfdnr": ("lfdnr", "laufendenummer"),
    "name1": ("name1", "name", "ansprechpartner"),
    "name2": ("name2", "firma", "firmenname"),
    "name3": ("name3", "zusatz"),
    "strasse": ("strasse", "straße", "str"),
    "plz": ("plz", "postleitzahl"),
    "ort": ("ort", "stadt"),
    "land": ("land", "landiso", "laenderkennzeichen"),
    "telefon": ("telefon1", "telefon", "tel"),
    "email": ("email", "mail"),
    "ust_id": ("umsatzsteuerid", "ustid", "ustidnr"),
    "kundenart": ("kategorie", "kundenart"),
    "preisstufe": ("preis16", "preisstufe", "preis"),
    "steuerart": ("steuerart", "steuer", "mwst", "steuerschlüssel", "steuerschluessel"),
    "zahlungsbedingung": ("zb1", "zb", "zahlungsbedingung"),
    "iban": ("iban",),
    "bic": ("swift", "bic"),
    "bank": ("bank", "bankname"),
    "kontoinhaber": ("kontoinhaber",),
    "bemerkung": ("bemerkung",),
    "hinweis": ("hinweis",),
    "erstkontakt": ("eingabedatum", "erstkontakt"),
    "kreditlimit": ("limit", "kreditlimit"),
    "partner_anrede": ("anrede", "anredefirma", "anredekunde", "anredelieferant"),
    "anrede": ("anredeansprech", "anredeansprechpartner", "anredeperson", "anredekontakt"),
    "online": ("online", "shopzugang"),
}
KUNDENART = {"ek": Kundenart.ENDKUNDE, "endkunde": Kundenart.ENDKUNDE, "privat": Kundenart.ENDKUNDE,
             "gk": Kundenart.GEWERBLICH, "gewerblich": Kundenart.GEWERBLICH, "gewerblicherendkunde": Kundenart.GEWERBLICH,
             "gh": Kundenart.WIEDERVERKAEUFER, "wiederverkaeufer": Kundenart.WIEDERVERKAEUFER,
             "wiederverkäufer": Kundenart.WIEDERVERKAEUFER, "haendler": Kundenart.WIEDERVERKAEUFER, "händler": Kundenart.WIEDERVERKAEUFER}
LAENDER = {"deutschland": "DE", "germany": "DE", "österreich": "AT", "oesterreich": "AT", "austria": "AT", "schweiz": "CH",
           "niederlande": "NL", "holland": "NL", "belgien": "BE", "luxemburg": "LU", "frankreich": "FR", "italien": "IT",
           "spanien": "ES", "polen": "PL", "dänemark": "DK", "daenemark": "DK", "tschechien": "CZ", "türkei": "TR",
           "tuerkei": "TR", "großbritannien": "GB", "grossbritannien": "GB", "vereinigtes königreich": "GB",
           "england": "GB", "irland": "IE", "china": "CN", "hongkong": "HK", "honkong": "HK", "taiwan": "TW", "japan": "JP",
           "südkorea": "KR", "korea": "KR", "usa": "US", "vereinigte staaten": "US", "kanada": "CA", "schweden": "SE",
           "norwegen": "NO", "finnland": "FI", "portugal": "PT", "griechenland": "GR", "ungarn": "HU", "slowakei": "SK",
           "slowenien": "SI", "kroatien": "HR", "rumänien": "RO", "bulgarien": "BG", "litauen": "LT", "lettland": "LV",
           "estland": "EE", "zypern": "CY", "malta": "MT", "liechtenstein": "LI", "israel": "IL", "indien": "IN",
           "vereinigte arabische emirate": "AE", "russland": "RU", "ukraine": "UA", "serbien": "RS", "bosnien": "BA"}
JA, NEIN = {"1", "ja", "j", "x", "true", "wahr"}, {"", "0", "nein", "n", "false", "falsch"}
# Felder am Kunden, die der Import setzt (für die Erkennung „geändert“)
KUNDENFELDER = ("anrede_id", "name1", "name2", "strasse", "plz", "ort", "land", "telefon", "email", "email_weitere", "ust_id", "kundenart",
                "preisstufe", "steuerart", "zahlungsbedingung_id", "iban", "bic", "bank", "kontoinhaber", "hinweis")


def adressen(wert) -> list:
    return [a.strip() for a in re.split(r"[,;\s]+", text(wert)) if a.strip()]


def spalten_finden(kopf) -> dict:
    namen = [kopfname(k) for k in kopf]
    spalten = {}
    for feld, moegliche in SPALTEN.items():
        treffer = next((namen.index(n) for n in moegliche if n in namen), None)
        if treffer is not None:
            spalten[feld] = treffer
    # Mention hat „Titel“ zweimal; die zweite enthält die Anrede als Zahl (1 = Herr, 2 = Frau)
    spalten.update(titel_spalten(namen, spalten))
    fehlend = [n for n, feld in (("Kundennummer", "nummer"), ("Name 1 oder Name 2", "name1")) if feld not in spalten
               and not (feld == "name1" and "name2" in spalten)]
    if fehlend:
        raise ImportFehler(f"In der Kopfzeile fehlt: {', '.join(fehlend)}.")
    return spalten


def _datum(wert):
    if isinstance(wert, datetime):
        return wert.date()
    if isinstance(wert, date):
        return wert
    t = text(wert)
    if not t:
        return None
    for muster in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d"):
        try:
            return datetime.strptime(t.split(" ")[0], muster).date()
        except ValueError:
            pass
    raise ValueError(f"Datum ungültig: '{t}'")


def _land(wert) -> str:
    t = text(wert)
    if not t:
        return ""
    if len(t) == 2 and t.isalpha():
        return t.upper()
    if t.lower() in LAENDER:
        return LAENDER[t.lower()]
    raise ValueError(f"Land unbekannt: '{t}' (bitte zweistelligen Ländercode wie DE, AT, NL angeben)")


def _ganzzahl(wert, feld) -> int:
    t = text(wert).replace(",", ".")
    try:
        return int(float(t))
    except ValueError:
        raise ValueError(f"Spalte {feld}: keine Zahl: '{t}'")


def titel_spalten(namen, spalten) -> dict:
    """Mention (Hinweis des Nutzers 01.12.2026): „Anrede“ ist die Anrede des Kunden/Lieferanten, „Titel“ die der Person, beide
    als Nummer der Anrede-Tabelle (Verwaltung → Anreden, auf dem Server 1 Herr, 2 Frau, 3 Firma). Stehen zwei Spalten „Titel“ und keine „Anrede“ in der
    Kopfzeile, ist die erste die des Kunden/Lieferanten und die zweite die der Person."""
    titel = [i for i, n in enumerate(namen) if n == "titel"]
    neu = {}
    if len(titel) > 1:
        neu["anrede"] = titel[1]
        neu["partner_anrede"] = titel[0]
    elif titel:
        neu["anrede"] = titel[0]
    # eigene Spalten („Anrede-Firma“, „Anrede-Ansprech“) haben Vorrang
    return {feld: i for feld, i in neu.items() if feld not in spalten}


def partner_anrede(wert, anreden):
    """Anrede des Kunden/Lieferanten: Nummer aus der Anrede-Tabelle (Verwaltung → Anreden) oder deren Bezeichnung."""
    t = text(wert)
    if t in ("", "0"):
        return None
    if t.isdigit():
        treffer = next((a for a in anreden.values() if a.nummer == int(t)), None)
    else:
        treffer = anreden.get(t.lower())
    if treffer is None:
        raise ValueError(f"Anrede {t} gibt es nicht (Verwaltung → Anreden: "
                         f"{', '.join(f'{a.nummer} = {a.bezeichnung}' for a in sorted(anreden.values(), key=lambda a: a.nummer))}).")
    return treffer


def _anrede(wert, anreden):
    """Anrede des Ansprechpartners: wie beim Kunden/Lieferanten über die Nummer der Anrede-Tabelle (Vorgabe des Nutzers
    01.12.2026, Spalte „Titel“) oder die Bezeichnung."""
    return partner_anrede(wert, anreden)


def importieren(dateiname: str, inhalt: bytes) -> dict:
    """Gibt {neu, geaendert, gleich, ansprechpartner} zurück; wirft ImportFehler mit allen fehlerhaften Zeilen."""
    zeilen = datei_lesen(dateiname, inhalt)
    if not zeilen:
        raise ImportFehler("Die Datei ist leer.")
    spalten = spalten_finden(zeilen[0])

    def zellen(zeile):
        def zelle(feld):
            i = spalten.get(feld)
            wert = zeile[i] if i is not None and i < len(zeile) else ""
            return "" if wert is None else wert
        return zelle

    # Zeilen zu Kunden zusammenfassen: gleiche Nummer, ohne Nummer gleicher Firmenname (partner_gruppen)
    eintraege, fehler = [], []
    for nr, zeile in enumerate(zeilen[1:], start=2):
        if not any(text(w) for w in zeile):
            continue
        zelle = zellen(zeile)
        if len(text(zelle("nummer"))) > 20:
            fehler.append(f"Zeile {nr}: Kundennummer {text(zelle('nummer'))} ist länger als 20 Zeichen.")
            continue
        eintraege.append((nr, zelle))
    gruppen = gruppieren(eintraege, lambda e: text(e[1]("nummer")), lambda e: text(e[1]("name2")), Kunde, fehler)

    zb = {z.nummer: z for z in Zahlungsbedingung.objects.exclude(nummer=None)}
    anreden = {a.bezeichnung.lower(): a for a in Anrede.objects.all()}
    geplant = []
    for nummer, gruppe in gruppen:
        def lfd(eintrag):
            try:
                return (0, float(text(eintrag[1]("lfdnr")).replace(",", ".")))
            except ValueError:
                return (1, eintrag[0])
        gruppe.sort(key=lfd)
        erste_nr, _ = gruppe[0]

        def erster(feld):
            return next((text(z(feld)) for _, z in gruppe if text(z(feld))), "")

        try:
            k = Kunde.objects.filter(nummer__iexact=nummer).first() if nummer else None
            neu = k is None
            if neu:
                k = Kunde(nummer=nummer or "")  # ohne Nummer: nächste freie beim Speichern
            vorher = {f: getattr(k, f) for f in KUNDENFELDER}
            firma = erster("name2") or erster("name1")
            if firma:
                k.name1 = firma
            for feld, spalte in (("name2", "name3"), ("strasse", "strasse"), ("plz", "plz"), ("ort", "ort"),
                                 ("telefon", "telefon"), ("ust_id", "ust_id"), ("iban", "iban"), ("bic", "bic"),
                                 ("bank", "bank"), ("kontoinhaber", "kontoinhaber")):
                if erster(spalte):
                    setattr(k, feld, erster(spalte))
            if k.iban and not k.kontoinhaber:
                k.kontoinhaber = k.name1
            if erster("land"):
                k.land = _land(erster("land"))
            alle_mails = list(dict.fromkeys(a for _, z in gruppe for a in adressen(z("email"))))
            if alle_mails:
                k.email = alle_mails[0]
                k.email_weitere = ", ".join(alle_mails[1:])
            if erster("kundenart"):
                art = KUNDENART.get(kopfname(erster("kundenart")))
                if art is None:
                    raise ValueError(f"Kundenart unbekannt: '{erster('kundenart')}' (EK, GK oder GH)")
                k.kundenart = art
            if erster("preisstufe"):
                k.preisstufe = min(max(_ganzzahl(erster("preisstufe"), "Preisstufe"), 1), 3)  # Mention 1–6, WaWOK VK1–VK3
            if erster("steuerart"):
                steuer = _ganzzahl(erster("steuerart"), "Steuerart")
                if steuer not in (1, 2, 3):
                    raise ValueError(f"Steuerart muss 1, 2 oder 3 sein: '{erster('steuerart')}'")
                k.steuerart = steuer
            if erster("zahlungsbedingung") not in ("", "0"):
                zb_nr = _ganzzahl(erster("zahlungsbedingung"), "Zahlungsbedingung")
                if zb_nr not in zb:
                    raise ValueError(f"Zahlungsbedingung {zb_nr} gibt es nicht (Verwaltung → Zahlungsbedingungen).")
                k.zahlungsbedingung = zb[zb_nr]
            hinweis = "\n".join(t for t in (erster("bemerkung"), erster("hinweis")) if t)
            if hinweis:
                k.hinweis = hinweis
            if erster("partner_anrede") not in ("", "0"):
                k.anrede = partner_anrede(erster("partner_anrede"), anreden)
            erstkontakt = next((_datum(z("erstkontakt")) for _, z in gruppe if _datum(z("erstkontakt"))), None)
            limit = erster("kreditlimit")
            limit = geld(limit) if limit else None
            kontakte = []
            for nr, z in gruppe:
                name = text(z("name1")) or text(z("name3"))
                mails = adressen(z("email"))
                if not name and not mails:
                    continue
                online = text(z("online")).lower()
                if online not in JA | NEIN:
                    raise ValueError(f"Spalte Online: Inhalt ungültig: '{text(z('online'))}' (0 oder 1)")
                kontakte.append({"nachname": (name or "Ansprechpartner")[:100], "anrede": _anrede(z("anrede"), anreden),
                                 "email": mails[0] if mails else "", "telefon": text(z("telefon")),
                                 "shop_zugang": (online in JA) if online else None})  # leer: bleibt
            if neu and not k.name1:
                raise ValueError("Name fehlt (Name 1 oder Name 2).")
            k.clean_fields(exclude=["zahlungsbedingung", "anrede", "standard_versandart", "erstkontakt",
                                    *([] if nummer else ["nummer"])])
            for kontakt in kontakte:
                Ansprechpartner(**{f: w for f, w in kontakt.items() if w is not None}).clean_fields(
                    exclude=["kunde", "lieferant", "mandant", "anrede"])
        except ValueError as e:
            fehler.append(f"Zeile {erste_nr} (Kunde {nummer or 'neu'}): {e}")
            continue
        except ValidationError as e:
            fehler.append(f"Zeile {erste_nr} (Kunde {nummer or 'neu'}): " + " ".join(
                f"{Kunde._meta.get_field(f).verbose_name if f in [x.name for x in Kunde._meta.fields] else f}: {' '.join(m)}"
                for f, m in e.message_dict.items()))
            continue
        geaendert = neu or any(getattr(k, f) != w for f, w in vorher.items())
        geplant.append((k, neu, geaendert, erstkontakt, limit, kontakte))
    if fehler:
        raise ImportFehler("Nichts importiert. Bitte diese Zeilen in der Datei korrigieren:", fehler)

    ergebnis = {"neu": 0, "geaendert": 0, "gleich": 0, "ansprechpartner": 0}
    mandanten = list(Mandant.objects.all())
    try:
        with transaction.atomic():
            for k, neu, geaendert, erstkontakt, limit, kontakte in geplant:
                if not k.nummer:  # erst jetzt: alle Nummern aus der Datei sind schon gespeichert
                    k.nummer = Stammnummer.naechste(Stammnummer.Art.KUNDE)
                if geaendert:
                    k.save()
                if erstkontakt and erstkontakt != k.erstkontakt:
                    Kunde.objects.filter(pk=k.pk).update(erstkontakt=erstkontakt)  # Feld wird sonst beim Anlegen gesetzt
                    geaendert = True
                for m in mandanten:  # Kunden gelten für beide Mandanten
                    km, angelegt = KundeMandant.objects.get_or_create(kunde=k, mandant=m)
                    if limit is not None and km.kreditlimit != limit:
                        km.kreditlimit = limit
                        km.save()
                        geaendert = True
                hat_haupt = k.ansprechpartner.filter(hauptkontakt=True).exists() if not neu else False
                for i, kontakt in enumerate(kontakte):
                    werte = {f: w for f, w in kontakt.items() if f != "nachname" and w not in ("", None)}
                    if i == 0 and not hat_haupt:
                        werte["hauptkontakt"] = True
                    ap, angelegt = Ansprechpartner.objects.get_or_create(kunde=k, nachname=kontakt["nachname"], defaults=werte)
                    if not angelegt and any(getattr(ap, f) != w for f, w in werte.items()):
                        for f, w in werte.items():
                            setattr(ap, f, w)
                        ap.save()
                        angelegt = True
                    if angelegt:
                        ergebnis["ansprechpartner"] += 1
                        geaendert = True
                ergebnis["neu" if neu else "geaendert" if geaendert else "gleich"] += 1
    except (IntegrityError, DataError):
        raise ImportFehler("Nichts importiert: Zwei Kundennummern gelten für die Datenbank als gleich. Bitte die Schreibweise prüfen.")
    return ergebnis
