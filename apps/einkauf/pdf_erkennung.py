"""Vorschlagswerte aus dem Text einer Lieferantenrechnung (PDF mit Textebene) nach festen Regeln – lokal, ohne Dienst und ohne KI
(Entscheidung des Inhabers 24.12.2026). Reine Funktionen ohne Datenbank: Text rein, Werte raus. Grundsatz: Was unsicher oder
widersprüchlich ist, bleibt leer (None) – gebucht wird nie von selbst, der Benutzer prüft das vorbelegte Formular."""
import re
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal


@dataclass(frozen=True)
class LieferantDaten:
    pk: int
    name: str
    ust_id: str = ""
    iban: str = ""
    domains: tuple = ()


@dataclass(frozen=True)
class EigeneDaten:
    """Angaben der eigenen Firmen: sie stehen als Empfänger im Text und dürfen keinen Lieferanten treffen."""
    ust_ids: tuple = ()
    ibans: tuple = ()
    namen: tuple = ()
    domains: tuple = ()


FREEMAIL = {"gmail.com", "googlemail.com", "gmx.de", "gmx.net", "web.de", "t-online.de", "outlook.com", "outlook.de", "hotmail.com",
            "hotmail.de", "live.de", "yahoo.com", "yahoo.de", "aol.com", "freenet.de", "icloud.com"}

CENT = Decimal("0.01")
BETRAG = re.compile(r"(?<![\d.,])-?(?:\d{1,3}(?:\.\d{3})+|\d+),\d{2}(?!\d|[.,]\d)(?!\s*%)")
PROZENT = re.compile(r"(?<![\d.,])(\d{1,2}(?:[.,]\d{1,2})?)\s*%")
MONATE = {"januar": 1, "februar": 2, "märz": 3, "maerz": 3, "april": 4, "mai": 5, "juni": 6, "juli": 7, "august": 8, "september": 9,
          "oktober": 10, "november": 11, "dezember": 12, "january": 1, "february": 2, "march": 3, "may": 5, "june": 6, "july": 7,
          "october": 10, "december": 12}
DATUM = re.compile(r"(?<![\d.])(?:(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})|(\d{4})-(\d{2})-(\d{2})|(\d{1,2})\.?\s+("
                   + "|".join(MONATE) + r")\s+(\d{4}))(?!\d)", re.I)


def zeilen_aus(text: str) -> list:
    return [z for z in (" ".join(zeile.split()) for zeile in (text or "").replace("\xa0", " ").splitlines()) if z]


def dezimal(wert: str) -> Decimal:
    return Decimal(wert.replace(".", "").replace(",", "."))


def betraege(zeile: str) -> list:
    return [dezimal(m.group()) for m in BETRAG.finditer(zeile)]


def daten_in(zeile: str) -> list:
    ergebnis = []
    for m in DATUM.finditer(zeile):
        if m[1]:
            tag, monat, jahr = int(m[1]), int(m[2]), int(m[3]) + (2000 if len(m[3]) == 2 else 0)
        elif m[4]:
            jahr, monat, tag = int(m[4]), int(m[5]), int(m[6])
        else:
            tag, monat, jahr = int(m[7]), MONATE[m[8].lower()], int(m[9])
        try:
            ergebnis.append(date(jahr, monat, tag))
        except ValueError:
            pass
    return ergebnis


def eindeutig(werte):
    """Der eine Wert – bei keinem oder mehreren verschiedenen wird nicht geraten."""
    verschieden = set(werte)
    return verschieden.pop() if len(verschieden) == 1 else None


# ---- Lieferant -----------------------------------------------------------------------------------

def kompakt(text: str) -> str:
    """Zum Vergleichen von USt-ID und IBAN: ohne Leerzeichen, Punkte, Striche; groß."""
    return "".join(c for c in (text or "") if c.isalnum()).upper()


def wortfolge(text: str) -> str:
    return " " + " ".join(re.sub(r"[^\w]+", " ", (text or "").lower()).split()) + " "


def domains_in(text: str) -> set:
    return {d.lower().strip(".") for d in re.findall(r"(?:@|\bwww\.)([\w\-]+(?:\.[\w\-]+)*\.[A-Za-z]{2,})", text or "")}


USTID_MUSTER = re.compile(r"\b(?:DE ?\d{3} ?\d{3} ?\d{3}|ATU ?\d{8}|NL ?\d{9} ?B ?\d{2})\b")


def lieferant_erkennen(text: str, lieferanten, eigene: EigeneDaten):
    """(pk, Merkmal, Hinweis). Reihenfolge: USt-ID, IBAN, E-Mail-/Web-Domain, Firmenname. Treffen mehrere Lieferanten oder
    widersprechen sich die Merkmale, bleibt das Feld leer. (Eine Steuernummer führen die Lieferanten-Stammdaten nicht.)"""
    zeilen = [kompakt(z) for z in zeilen_aus(text)]
    eigene_ust, eigene_iban = {kompakt(u) for u in eigene.ust_ids if u}, {kompakt(i) for i in eigene.ibans if i}

    def steht_da(wert, mindestens, gesperrt):
        return len(wert) >= mindestens and wert not in gesperrt and any(wert in z for z in zeilen)

    nach_ust = {lf.pk for lf in lieferanten if steht_da(kompakt(lf.ust_id), 8, eigene_ust)}
    nach_iban = {lf.pk for lf in lieferanten if steht_da(kompakt(lf.iban), 15, eigene_iban)}
    fremd = domains_in(text) - {d.lower() for d in eigene.domains} - FREEMAIL
    nach_domain = {lf.pk for lf in lieferanten
                   if any(d == f or f.endswith("." + d) for d in (x.lower() for x in lf.domains) if d not in FREEMAIL for f in fremd)}
    worte = wortfolge(text)
    eigene_namen = {wortfolge(n) for n in eigene.namen if n}
    namen = {lf.pk: wortfolge(lf.name) for lf in lieferanten if len(lf.name.strip()) >= 4}
    nach_name = {pk for pk, n in namen.items() if n in worte and n not in eigene_namen}
    # „Techdata“ steckt auch in „Techdata Distribution AG“: der längere Name zählt
    nach_name = {pk for pk in nach_name if not any(namen[pk] != namen[a] and namen[pk] in namen[a] for a in nach_name)}

    stufen = [("USt-ID", nach_ust), ("IBAN", nach_iban), ("E-Mail-/Web-Adresse", nach_domain), ("Firmenname", nach_name)]
    if len(nach_ust) == 1 and len(nach_iban) == 1 and nach_ust != nach_iban:
        return None, "", "USt-ID und IBAN im Text gehören zu verschiedenen Lieferanten."
    for i, (merkmal, treffer) in enumerate(stufen):
        if not treffer:
            continue
        for _, weitere in stufen[i + 1:]:  # mehrere Treffer: mit den schwächeren Merkmalen eingrenzen
            if len(treffer) > 1 and treffer & weitere:
                treffer = treffer & weitere
        if len(treffer) > 1:
            return None, "", f"Mehrere Lieferanten passen ({merkmal}) – bitte wählen."
        pk = next(iter(treffer))
        lf = next(x for x in lieferanten if x.pk == pk)
        if merkmal not in ("USt-ID", "IBAN") and kompakt(lf.ust_id):
            im_text = {kompakt(u) for z in zeilen_aus(text) for u in USTID_MUSTER.findall(z)} - eigene_ust
            if im_text and kompakt(lf.ust_id) not in im_text:
                return None, "", f"{lf.name} passt nach {merkmal}, die USt-ID im Text ist aber eine andere – bitte prüfen."
        return pk, merkmal, ""
    return None, "", ""


# ---- Rechnungsnummer, Datum, Fälligkeit, Skonto ----------------------------------------------------

NUMMER_LABEL = re.compile(r"(?:rechnungs?[- ]?(?:nr|nummer|no)\b\.?|rechnungs?-?(?:nr|nummer)\.?|rechnung\s*#|beleg[- ]?(?:nr|nummer)\b\.?"
                          r"|invoice\s*(?:no\b\.?|number\b|num\b\.?|#)|\bre\.?-?nr\b\.?)", re.I)
NUMMER_TOKEN = re.compile(r"^(?:[A-Za-z]{1,4} )?[A-Za-z0-9][A-Za-z0-9\-/_.]*")


def nummer_aus(rest: str):
    m = NUMMER_TOKEN.match(rest)
    if not m:
        return None
    wert = m.group().rstrip(".-/_")
    if len(wert) < 3 or len(wert) > 60 or not any(c.isdigit() for c in wert) or DATUM.fullmatch(wert) or BETRAG.fullmatch(wert):
        return None
    return wert


def rechnungsnummer_erkennen(zeilen):
    gefunden = []
    for i, zeile in enumerate(zeilen):
        for m in NUMMER_LABEL.finditer(zeile):
            rest = zeile[m.end():].lstrip(" :.#|")
            wert = nummer_aus(rest)
            if wert is None and m.start() == 0 and not any(c.isdigit() for c in rest) and i + 1 < len(zeilen):
                wert = nummer_aus(zeilen[i + 1])  # Spaltenüberschrift oder Beschriftung über dem Wert
            if wert:
                gefunden.append(wert)
    if not gefunden:  # Überschrift „Rechnung RE-2026-0815“
        for zeile in zeilen:
            m = re.match(r"^(?:Rechnung|Invoice)\s+((?:[A-Z]{1,4}[-/ ]?)?\d[\d\-/]{3,})$", zeile, re.I)
            if m:
                gefunden.append(m[1])
    return eindeutig(gefunden)


def datum_nach(zeilen, muster):
    """Alle Datumswerte zu einer Beschriftung: dahinter in derselben Zeile, sonst in der Zeile darunter (Tabellenkopf)."""
    gefunden = []
    for i, zeile in enumerate(zeilen):
        for m in muster.finditer(zeile):
            hinten = daten_in(zeile[m.end():])
            if hinten:
                gefunden.append(hinten[0])
            elif not daten_in(zeile) and i + 1 < len(zeilen):
                darunter = daten_in(zeilen[i + 1])
                spalten = [s.start() for s in re.finditer(r"datum|date\b", zeile, re.I)]
                if len(darunter) == 1:
                    gefunden.append(darunter[0])
                elif darunter and len(darunter) == len(spalten):  # mehrere Datumsspalten: die an derselben Stelle
                    gefunden.append(darunter[sum(1 for s in spalten if s < m.end() - 5)])
    return gefunden


def datum_erkennen(zeilen, heute):
    gefunden = datum_nach(zeilen, re.compile(r"rechnungsdatum|belegdatum|invoice date|date of invoice|rechnung vom", re.I))
    if not gefunden:
        ohne_fremde = [z for z in zeilen if not re.search(r"(due|order|delivery|shipping|ship) date", z, re.I)]
        gefunden = datum_nach(ohne_fremde, re.compile(r"(?<!\S)(?:datum|date)\b", re.I))
    if not gefunden:  # „Köln, den 12.03.2026“
        gefunden = [daten_in(z)[0] for z in zeilen
                    if re.match(r"^[^\d,]{2,40}, (?:den )?\d{1,2}\.\s?\w+\.?\s?\d{2,4}$", z) and daten_in(z)]
    wert = eindeutig(gefunden)
    return wert if wert and wert <= heute else None


def faellig_erkennen(zeilen, rechnungsdatum):
    ohne_skonto = [z for z in zeilen if "skonto" not in z.lower()]
    gefunden = datum_nach(ohne_skonto, re.compile(r"fällig\w*|faellig\w*|zahlbar bis|zu zahlen bis|due date|payable by", re.I))
    if not gefunden and rechnungsdatum:
        for zeile in ohne_skonto:
            m = re.search(r"(?:zahlbar|zahlung|zahlungsziel)\D{0,25}?(\d{1,3}) Tage", zeile, re.I)
            if m:
                gefunden.append(rechnungsdatum + timedelta(days=int(m[1])))
    wert = eindeutig(gefunden)
    if wert and rechnungsdatum and not rechnungsdatum <= wert <= rechnungsdatum + timedelta(days=365):
        return None
    return wert


def skonto_erkennen(zeilen, rechnungsdatum):
    """(Prozent, bis) – nur beides zusammen und eindeutig."""
    gefunden = []
    for zeile in zeilen:
        if "skonto" not in zeile.lower():
            continue
        saetze = PROZENT.findall(zeile)
        if len(saetze) != 1:
            continue
        satz = Decimal(saetze[0].replace(",", "."))
        bis = None
        m = re.search(r"\bbis (?:zum )?(.*)", zeile, re.I)
        if m and daten_in(m[1]):
            bis = daten_in(m[1])[0]
        elif rechnungsdatum and (t := re.search(r"(\d{1,3}) Tage", zeile, re.I)):
            bis = rechnungsdatum + timedelta(days=int(t[1]))
        if 0 < satz < 100 and bis and (not rechnungsdatum or bis >= rechnungsdatum):
            gefunden.append((satz, bis))
    return eindeutig(gefunden) or (None, None)


# ---- Beträge ---------------------------------------------------------------------------------------

STEUER_ZUERST = re.compile(r"^(?:zzgl\.?|zuzüglich|plus|inkl\.?|enthaltene)?\s*(?:\d{1,2}(?:,\d+)?\s*%\s*)?"
                           r"(?:mwst|ust|umsatzsteuer|mehrwertsteuer|vat)\b", re.I)
STEUER = re.compile(r"\b(?:mwst|ust|umsatzsteuer|mehrwertsteuer|vat|steuerbetrag)\b", re.I)
STEUER_NICHT = re.compile(r"ust[-. ]{0,2}id|vat[- ]?(?:id|reg|no)|steuer-?(?:nr|nummer)", re.I)
NETTO = re.compile(r"netto|net amount|net total|subtotal", re.I)
BRUTTO = re.compile(r"brutto|rechnungsbetrag|rechnungssumme|gesamtbetrag|gesamtsumme|endbetrag|endsumme|zahlbetrag|zu zahlen"
                    r"|amount due|total", re.I)
STEUERFREI = re.compile(r"steuerfrei|steuerschuldnerschaft|reverse charge|innergemeinschaftlich|tax[- ]exempt|ausfuhrlieferung"
                        r"|(?<![\d,.])0(?:,0+)?\s*%\s*(?:mwst|ust|umsatzsteuer|vat)|(?:mwst|ust|umsatzsteuer|vat)\.?\s*0(?:,0+)?\s*%", re.I)
NUR_BETRAG = re.compile(r"^(?:€|EUR|USD|GBP|CHF)?\s*" + BETRAG.pattern + r"\s*(?:€|EUR|USD|GBP|CHF)?$")


def betraege_sammeln(zeilen):
    """(netto, brutto, steuer): Werte der beschrifteten Zeilen; steuer als {(Satz, Betrag)}, brutto_zeilen für die Währung."""
    netto, brutto, steuer, brutto_zeilen = set(), set(), set(), []
    for i, zeile in enumerate(zeilen):
        klein = zeile.lower()
        if "skonto" in klein or "bei zahlung" in klein:
            continue
        if STEUER_ZUERST.search(zeile):
            art = "steuer"
        elif NETTO.search(zeile):
            art = "netto"
        elif BRUTTO.search(zeile):
            art = "brutto"
        elif STEUER.search(zeile):
            art = "steuer"
        else:
            continue
        if art == "steuer" and STEUER_NICHT.search(zeile):
            continue
        werte, quelle = betraege(zeile), zeile
        if not werte and i + 1 < len(zeilen) and NUR_BETRAG.match(zeilen[i + 1]):
            werte, quelle = betraege(zeilen[i + 1]), f"{zeile} {zeilen[i + 1]}"
        if not werte:
            continue
        if art == "steuer":
            satz = PROZENT.search(zeile)
            steuer.add((Decimal(satz[1].replace(",", ".")) if satz else None, werte[-1]))
        elif art == "netto":
            netto.add(werte[-1])
        else:
            brutto.add(werte[-1])
            brutto_zeilen.append(quelle)
    return netto, brutto, steuer, brutto_zeilen


def tabellen_summen(zeilen, brutto):
    """Summenblock als Tabelle („Netto | MwSt | Brutto“, Werte darunter): {(netto, steuer, brutto)}."""
    for i, kopf in enumerate(zeilen):
        if betraege(kopf) or not all(re.search(m, kopf, re.I) for m in (r"netto|net\b", r"mwst|ust|steuer|vat", r"brutto|gesamt|total")):
            continue
        reihen = []
        for zeile in zeilen[i + 1:i + 6]:
            werte = betraege(zeile)[-3:]
            if len(werte) == 3 and abs(werte[0] + werte[1] - werte[2]) <= CENT:
                reihen.append(tuple(werte))
        if not reihen:
            continue
        if len(reihen) == 1:
            return {reihen[0]}
        summen = tuple(sum(r[k] for r in reihen) for k in range(3))
        for r in reihen:  # letzte Zeile ist die Summe der anderen
            if all(2 * r[k] == summen[k] for k in range(3)):
                return {r}
        return {summen} if summen[2] in brutto else set()
    return set()


def betraege_erkennen(zeilen, text):
    """(netto, steuer, brutto, hinweis) – nur, was zusammenpasst: Netto + Steuer = Brutto."""
    netto, brutto, steuer, _ = betraege_sammeln(zeilen)
    frei = bool(STEUERFREI.search(text))
    saetze = {satz for satz, _ in steuer if satz is not None}
    summen = {b for _, b in steuer}
    if len(steuer) > 1:
        summen.add(sum((b for _, b in steuer), Decimal("0")))

    def passt(n, s):
        return any(abs(s - n * satz / 100) <= 2 * CENT for satz in (saetze or {Decimal("19"), Decimal("7")}))

    netto = {n for n in netto if n > 0}
    brutto = {b for b in brutto if b > 0}
    dreier = set()
    if netto and brutto:
        for n in netto:
            for b in brutto:
                s = b - n
                if s < 0:
                    continue
                if steuer:
                    ok = any(abs(s - t) <= 2 * CENT for t in summen)
                else:
                    ok = (s == 0 and frei) or (s > 0 and passt(n, s))
                if ok:
                    dreier.add((n, s, b))
    elif not netto:
        dreier = tabellen_summen(zeilen, brutto)
        if dreier and brutto and not any(d[2] in brutto for d in dreier):
            return None, None, None, "Die Summen im Text widersprechen sich."
        if not dreier and brutto and steuer:
            dreier = {(b - t, t, b) for b in brutto for t in summen if 0 <= t < b and passt(b - t, t)}
        if not dreier and len(brutto) == 1 and not steuer:
            b = next(iter(brutto))
            return (b, Decimal("0.00"), b, "") if frei else (None, None, b, "")
    elif len(netto) == 1 and not brutto:
        return next(iter(netto)), None, None, ""
    if len(dreier) == 1:
        return (*next(iter(dreier)), "")
    if netto or brutto:
        return None, None, None, "Netto, Steuer und Brutto passen nicht eindeutig zusammen."
    return None, None, None, ""


def fremdwaehrung_erkennen(zeilen):
    """(Währung, Betrag) – nur wenn die Gesamtbeträge in einer Fremdwährung stehen und nirgends in Euro."""
    _, brutto, _, quellen = betraege_sammeln(zeilen)
    muster = {"USD": r"USD|US\$|\$", "GBP": r"GBP|£", "CHF": r"CHF", "CNY": r"CNY|RMB"}
    if not quellen or any(re.search(r"EUR|€", z) for z in quellen):
        return None, None
    code = eindeutig([c for c, m in muster.items() if any(re.search(m, z) for z in quellen)])
    return (code, eindeutig(brutto)) if code else (None, None)


# ---- Verknüpfung und Zusammenfassung ---------------------------------------------------------------

def kommt_vor(text: str, kennung: str) -> bool:
    """Steht eine bekannte Nummer (Bestellung, Wareneingang, Lieferschein) als ganzes Wort im Text?"""
    kennung = (kennung or "").strip()
    if len(kennung) < 4 or not any(c.isdigit() for c in kennung):
        return False
    return bool(re.search(r"(?<![\w\-/])" + re.escape(kennung) + r"(?![\w]|[\-/]\d)", text or "", re.I))


def erkenne(text: str, lieferanten=(), eigene: EigeneDaten = EigeneDaten(), heute: date = None) -> dict:
    heute = heute or date.today()
    zeilen = zeilen_aus(text)
    ergebnis = dict.fromkeys(("lieferant", "rechnungsnummer", "datum", "netto", "steuer", "brutto", "faellig", "skonto_prozent",
                              "skonto_bis", "betrag_fremd"))
    ergebnis.update(lieferant_merkmal="", waehrung="EUR", gutschrift=False, hinweise=[])
    if not zeilen:
        ergebnis["hinweise"].append("Kein Text im PDF (vermutlich ein Scan) – bitte von Hand erfassen.")
        return ergebnis
    ergebnis["lieferant"], ergebnis["lieferant_merkmal"], hinweis = lieferant_erkennen(text, list(lieferanten), eigene)
    if hinweis:
        ergebnis["hinweise"].append(hinweis)
    ergebnis["rechnungsnummer"] = rechnungsnummer_erkennen(zeilen)
    ergebnis["datum"] = datum_erkennen(zeilen, heute)
    ergebnis["faellig"] = faellig_erkennen(zeilen, ergebnis["datum"])
    ergebnis["skonto_prozent"], ergebnis["skonto_bis"] = skonto_erkennen(zeilen, ergebnis["datum"])
    ergebnis["gutschrift"] = any(re.match(r"^(?:Gutschrift|Rechnungskorrektur|Stornorechnung|Credit Note)"
                                          r"(?:\s+(?:Nr\.?|Nummer|No\.?)?\s*[:#]?\s*[\w\-/]*\d[\w\-/]*)?$", z, re.I) for z in zeilen)
    if ergebnis["gutschrift"]:
        ergebnis["hinweise"].append("Sieht nach einer Gutschrift aus – nicht als Rechnung erfassen (Beträge bleiben leer).")
        return ergebnis
    waehrung, fremd = fremdwaehrung_erkennen(zeilen)
    if waehrung:
        ergebnis.update(waehrung=waehrung, betrag_fremd=fremd)
        ergebnis["hinweise"].append(f"Rechnung in {waehrung}: bitte den gezahlten Euro-Betrag eintragen.")
        return ergebnis
    netto, steuer, brutto, hinweis = betraege_erkennen(zeilen, text)
    ergebnis.update(netto=netto, steuer=steuer, brutto=brutto)
    if hinweis:
        ergebnis["hinweise"].append(hinweis)
    return ergebnis
