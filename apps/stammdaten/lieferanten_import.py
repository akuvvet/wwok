"""Lieferanten aus CSV oder Excel in der Verwaltung importieren (Wunsch des Nutzers 01.12.2026).

Eine Zeile je Lieferant oder je Ansprechpartner: Zeilen mit derselben Lieferantennummer, ohne Nummer mit demselben
Firmennamen, sind ein Lieferant, ihre Personen seine Ansprechpartner (siehe partner_gruppen; die Nummer gewinnt).
Lieferanten gelten für beide Mandanten; nur unsere Kundennummer beim Lieferanten ist je Mandant verschieden und steht in
eigenen Spalten „Kundennummer <Kurzname des Mandanten>“, z. B. „Kundennummer OKAY“ und „Kundennummer ZONE“. Vorhandene
Lieferanten werden aktualisiert, leere Zellen lassen den alten Wert stehen. Alles oder nichts: Bei einem Fehler wird nichts
importiert.
"""
from django.core.exceptions import ValidationError
from django.db import DataError, IntegrityError, transaction

from apps.einkauf.preislisten import text
from apps.kern.models import Mandant

from .kunden_import import _anrede, _ganzzahl, _land, adressen, partner_anrede, titel_spalten
from .leistung_import import ImportFehler, datei_lesen, geld, kopfname
from .models import Anrede, Ansprechpartner, Lieferant, LieferantMandant, Stammnummer, Zahlungsbedingung
from .partner_gruppen import gruppieren

SPALTEN = {
    "nummer": ("lieferantennr", "lieferantennummer", "liefnr", "nummer", "nr"),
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
    # Ansprechpartner, je Zeile einer
    "partner_anrede": ("anrede", "anredefirma", "anredekunde", "anredelieferant"),
    "anrede": ("anredeansprech", "anredeansprechpartner", "anredeperson", "anredekontakt"),
    "vorname": ("vorname",),
    "nachname": ("nachname",),
    "ansprechpartner": ("ansprechpartner", "kontakt", "kontaktperson"),
    "abteilung": ("abteilung", "position"),
    "mobil": ("mobil", "handy", "mobiltelefon", "telefon2"),
}
TEXTFELDER = ("kurzname", "name1", "name2", "name3", "strasse", "plz", "ort", "telefon", "ust_id", "iban", "bic", "bank",
              "kontoinhaber")
GELDFELDER = ("mindestbestellwert", "versandkosten", "versandkostenfrei_ab")
FELDER = (*TEXTFELDER, *GELDFELDER, "anrede_id", "land", "email", "email_weitere", "webseite", "zahlungsbedingung_id", "lieferzeit_tage",
          "hinweis")
KDNR_VORSAETZE = ("kundennummer", "kundennr", "unserekundennummer", "unserekundennr", "kdnr")


def spalten_finden(kopf, mandanten, mandant=None) -> tuple:
    """(Spalten der Felder, {Mandant: Spalte für unsere Kundennummer}). Eine Spalte „Kunden-Nr.“ ohne Mandant (Mention-Export)
    gilt für den Mandanten, unter dem importiert wird (mandant); ohne ihn wird sie abgewiesen."""
    namen = [kopfname(k) for k in kopf]
    spalten = {}
    for feld, moegliche in SPALTEN.items():
        treffer = next((namen.index(n) for n in moegliche if n in namen), None)
        if treffer is not None:
            spalten[feld] = treffer
    spalten.update(titel_spalten(namen, spalten))
    kdnr = {}
    for m in mandanten:
        kurz = kopfname(m.kurzname)
        treffer = next((i for i, n in enumerate(namen) for v in KDNR_VORSAETZE if n in (v + kurz, kurz + v)), None)
        if treffer is not None:
            kdnr[m] = treffer
    ohne_mandant = [kopf[i] for i, n in enumerate(namen) if n in KDNR_VORSAETZE]
    if ohne_mandant and mandant is not None and mandant not in kdnr:
        kdnr[mandant] = next(i for i, n in enumerate(namen) if n in KDNR_VORSAETZE)
    elif ohne_mandant:
        beispiele = " und ".join(f"„Kundennummer {m.kurzname}“" for m in mandanten) or "„Kundennummer OKAY“"
        raise ImportFehler(f"Spalte „{ohne_mandant[0]}“: Unsere Kundennummer ist je Mandant verschieden. Bitte die Spalte "
                           f"nach dem Mandanten benennen, z. B. {beispiele}.")
    if "name1" not in spalten and "name2" not in spalten:
        raise ImportFehler("In der Kopfzeile fehlt: Name.")
    return spalten, kdnr


def importieren(dateiname: str, inhalt: bytes, mandant=None) -> dict:
    """Gibt {neu, geaendert, gleich, ansprechpartner} zurück; wirft ImportFehler mit allen fehlerhaften Zeilen. mandant: unter
    welchem Mandanten importiert wird (für eine Spalte „Kunden-Nr.“ ohne Mandant)."""
    zeilen = datei_lesen(dateiname, inhalt)
    if not zeilen:
        raise ImportFehler("Die Datei ist leer.")
    mandanten = list(Mandant.objects.order_by("kurzname"))
    spalten, kdnr_spalten = spalten_finden(zeilen[0], mandanten, mandant)
    # Mention-Aufbau wie beim Kundenstamm: „Name 2“ ist die Firma, „Name 1“ die Person, „Name 3“ ein Zusatz
    mention = "name1" in spalten and "name2" in spalten
    zb = {z.nummer: z for z in Zahlungsbedingung.objects.exclude(nummer=None)}
    anreden = {a.bezeichnung.lower(): a for a in Anrede.objects.all()}

    def zellen(zeile):
        def roh(feld):
            i = kdnr_spalten.get(feld) if isinstance(feld, Mandant) else spalten.get(feld)
            return text(zeile[i]) if i is not None and i < len(zeile) and zeile[i] is not None else ""

        def zelle(feld):
            if mention and feld == "name1":
                return roh("name2") or roh("name1")
            if mention and feld == "name2":
                return roh("name3")
            if mention and feld == "name3":
                return ""
            if mention and feld == "ansprechpartner":
                return roh("ansprechpartner") or (roh("name1") if roh("name2") else "")
            return roh(feld)
        return zelle

    eintraege, fehler = [], []
    for nr, zeile in enumerate(zeilen[1:], start=2):
        if not any(text(w) for w in zeile):
            continue
        zelle = zellen(zeile)
        if len(zelle("nummer")) > 20:
            fehler.append(f"Zeile {nr}: Lieferantennummer {zelle('nummer')} ist länger als 20 Zeichen.")
            continue
        eintraege.append((nr, zelle))
    gruppen = gruppieren(eintraege, lambda e: e[1]("nummer"), lambda e: e[1]("name1"), Lieferant, fehler, "Lieferantennummern")

    geplant = []
    for nummer, gruppe in gruppen:
        erste_nr = gruppe[0][0]

        def erster(feld, gruppe=gruppe):
            return next((z(feld) for _, z in gruppe if z(feld)), "")

        try:
            lf = Lieferant.objects.filter(nummer__iexact=nummer).first() if nummer else None
            neu = lf is None
            if neu:
                lf = Lieferant(nummer=nummer or "")  # ohne Nummer: nächste freie beim Speichern
            vorher = {f: getattr(lf, f) for f in FELDER}
            for feld in TEXTFELDER:
                if erster(feld):
                    setattr(lf, feld, erster(feld))
            for feld in GELDFELDER:
                if erster(feld):
                    setattr(lf, feld, geld(erster(feld)))
            if lf.iban and not lf.kontoinhaber:
                lf.kontoinhaber = lf.name1
            if erster("land"):
                lf.land = _land(erster("land"))
            mails = list(dict.fromkeys(a for _, z in gruppe for a in adressen(z("email"))))
            if mails:
                lf.email, lf.email_weitere = mails[0], ", ".join(mails[1:])
            if erster("webseite"):
                web = erster("webseite")
                lf.webseite = web if web.lower().startswith(("http://", "https://")) else f"https://{web}"
            if erster("lieferzeit_tage"):
                tage = _ganzzahl(erster("lieferzeit_tage"), "Lieferzeit")
                if not 0 <= tage <= 999:
                    raise ValueError(f"Lieferzeit ungültig: '{erster('lieferzeit_tage')}'")
                lf.lieferzeit_tage = tage
            if erster("zahlungsbedingung") not in ("", "0"):
                zb_nr = _ganzzahl(erster("zahlungsbedingung"), "Zahlungsbedingung")
                if zb_nr not in zb:
                    raise ValueError(f"Zahlungsbedingung {zb_nr} gibt es nicht (Verwaltung → Zahlungsbedingungen).")
                lf.zahlungsbedingung = zb[zb_nr]
            hinweis = "\n".join(t for t in (erster("bemerkung"), erster("hinweis")) if t)
            if hinweis:
                lf.hinweis = hinweis
            if erster("partner_anrede") not in ("", "0"):
                lf.anrede = partner_anrede(erster("partner_anrede"), anreden)
            if neu and not lf.name1:
                raise ValueError("Der Name fehlt.")
            kdnr = {}
            for m in kdnr_spalten:
                wert = erster(m)
                if len(wert) > 50:
                    raise ValueError(f"Kundennummer {m.kurzname} ist länger als 50 Zeichen.")
                if wert:
                    kdnr[m] = wert
            kontakte = []
            for _, z in gruppe:
                nachname = z("nachname") or z("ansprechpartner") or z("vorname")
                if not nachname:
                    continue
                zeilen_mails = adressen(z("email"))
                kontakte.append({"vorname": z("vorname")[:100] if z("nachname") else "", "nachname": nachname[:100],
                                 "anrede": _anrede(z("anrede"), anreden), "abteilung": z("abteilung")[:100],
                                 "email": zeilen_mails[0] if zeilen_mails else "", "telefon": z("telefon"),
                                 "mobil": z("mobil")})
            lf.clean_fields(exclude=["zahlungsbedingung", "anrede", "standard_versandart", *([] if nummer else ["nummer"])])
            for kontakt in kontakte:
                Ansprechpartner(**{f: w for f, w in kontakt.items() if w is not None}).clean_fields(
                    exclude=["kunde", "lieferant", "mandant", "anrede"])
        except ValueError as e:
            fehler.append(f"Zeile {erste_nr} (Lieferant {nummer or 'neu'}): {e}")
            continue
        except ValidationError as e:
            felder = {f.name: f.verbose_name for f in Lieferant._meta.fields}
            fehler.append(f"Zeile {erste_nr} (Lieferant {nummer or 'neu'}): " + " ".join(
                f"{felder.get(f, f)}: {' '.join(m)}" for f, m in e.message_dict.items()))
            continue
        geaendert = neu or any(getattr(lf, f) != w for f, w in vorher.items())
        geplant.append((lf, neu, geaendert, kdnr, kontakte))
    if fehler:
        raise ImportFehler("Nichts importiert. Bitte diese Zeilen in der Datei korrigieren:", fehler)

    ergebnis = {"neu": 0, "geaendert": 0, "gleich": 0, "ansprechpartner": 0}
    try:
        with transaction.atomic():
            for lf, neu, geaendert, kdnr, kontakte in geplant:
                if not lf.nummer:  # erst jetzt: alle Nummern aus der Datei sind schon gespeichert
                    lf.nummer = Stammnummer.naechste(Stammnummer.Art.LIEFERANT)
                if geaendert:
                    lf.save()
                for m in mandanten:  # Lieferanten gelten für beide Mandanten
                    lm, _ = LieferantMandant.objects.get_or_create(lieferant=lf, mandant=m)
                    if m in kdnr and lm.unsere_kundennummer != kdnr[m]:
                        lm.unsere_kundennummer = kdnr[m]
                        lm.save()
                        geaendert = True
                hat_haupt = (not neu) and lf.ansprechpartner.filter(hauptkontakt=True).exists()
                for i, kontakt in enumerate(kontakte):
                    werte = {f: w for f, w in kontakt.items() if f not in ("vorname", "nachname") and w not in ("", None)}
                    if i == 0 and not hat_haupt:
                        werte["hauptkontakt"] = True
                    ap, angelegt = Ansprechpartner.objects.get_or_create(
                        lieferant=lf, vorname=kontakt["vorname"], nachname=kontakt["nachname"], defaults=werte)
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
        raise ImportFehler("Nichts importiert: Zwei Lieferantennummern gelten für die Datenbank als gleich. Bitte die Schreibweise prüfen.")
    return ergebnis
