"""
Filtermerkmale für den Shop (Wunsch des Nutzers 18.12.2026, Version 0.62.26).

Notebooks und PC-Systeme bekommen in Shopware Eigenschaften (Properties), nach denen Kunden filtern können:
Prozessor (Serie), Arbeitsspeicher, SSD, Grafik, Betriebssystem, Office und bei Notebooks die Displaygröße (in Stufen).
Preis und Hersteller filtert Shopware selbst.

Welche Artikel: alle in den Kategorien, die beim Shop unter „Kategorien mit Filtermerkmalen“ stehen, samt Unterkategorien
(Vorgabe Notebook und PC-Systeme). Woher die Werte kommen:
- PC-Systeme (G-Artikel aus einer Systemvorlage): aus den Teilen je Platz (CPU, Arbeitsspeicher, SSD, Grafikkarte, Betriebssystem,
  Office). Ohne Grafikkarte = „Onboard-Grafik“, ohne Betriebssystem = „ohne Betriebssystem“.
- Alle anderen (Notebooks, Katalogartikel): aus Bezeichnung und erweiterter Bezeichnung.
Was sich nicht sicher ablesen lässt, fehlt; es wird nichts geraten.
"""
import re

from django.utils.html import strip_tags

# Schlüssel → Name der Eigenschaft im Shop; die Reihenfolge ist die der Filter
GRUPPEN = {
    "cpu": "Prozessor",
    "ram": "Arbeitsspeicher",
    "ssd": "SSD",
    "grafik": "Grafik",
    "os": "Betriebssystem",
    "office": "Office",
    "display": "Displaygröße",
}
NACH_POSITION = {"ram", "ssd", "display"}  # Zahlenwerte: im Filter nach Größe statt nach dem Alphabet

ONBOARD = "Onboard-Grafik"
OHNE_OS = "ohne Betriebssystem"
MIT_OFFICE, OHNE_OFFICE = "mit Office", "ohne Office"
DISPLAY_STUFEN = [(14, "bis 13,9 Zoll", 1), (15, "14 Zoll", 2), (17, "15–16 Zoll", 3), (99, "ab 17 Zoll", 4)]
RAM_GROESSEN = {2, 4, 6, 8, 12, 16, 18, 20, 24, 32, 36, 48, 64, 96, 128, 192, 256}

_GPU = re.compile(r"\b(RTX|GTX|RX)\s*-?\s*(\d{4})\s*-?\s*(Ti|XT|GRE|SUPER)?(?![a-z])", re.I)
_GPU_ZUSATZ = {"TI": "Ti", "SUPER": "SUPER", "XT": "XT", "GRE": "GRE"}


# -- Werte aus Text --------------------------------------------------------------------------------------

def cpu(t: str) -> str:
    """Prozessor-Serie: „Intel Core i5“, „Intel Core Ultra 7“, „Intel Core 5“, „AMD Ryzen 7“ …"""
    m = re.search(r"\bRyzen\s*AI\s*([3579])\b", t, re.I)
    if m:
        return f"AMD Ryzen AI {m.group(1)}"
    m = re.search(r"\bRyzen\s*([3579])\b", t, re.I) or re.search(r"\bRYZ\s*([3579])(?!\d)", t, re.I) \
        or re.search(r"\bR([3579])[-\s]\d{4}[A-Z]{0,2}\b", t)
    if m:
        return f"AMD Ryzen {m.group(1)}"
    m = re.search(r"\bUltra\s*([3579])\b", t, re.I)
    if m:
        return f"Intel Core Ultra {m.group(1)}"
    m = re.search(r"(?<![A-Za-z0-9])i([3579])(?![0-9a-z])", t, re.I)
    if m:
        return f"Intel Core i{m.group(1)}"
    m = re.search(r"\bCore\s*([3579])\s+\d{3}[A-Z]{0,2}\b", t, re.I)
    if m:
        return f"Intel Core {m.group(1)}"
    for muster, name in ((r"\bCeleron\b", "Intel Celeron"), (r"\bPentium\b", "Intel Pentium"), (r"\bAthlon\b", "AMD Athlon"),
                         (r"\b(?:Intel\s+)?N(?:50|97|100|150|200|250|300|305|355)\b", "Intel N-Serie")):
        if re.search(muster, t, re.I):
            return name
    m = re.search(r"\bApple\s+M([1-9])\b", t, re.I)
    return f"Apple M{m.group(1)}" if m else ""


def _zahl(text: str) -> float:
    return float(text.replace(",", "."))


def _ist_gpu_speicher(t: str, start: int, ende: int) -> bool:
    """GB-Angabe einer Grafikkarte („RTX 4060 8GB“, „8GB GDDR6“) ist kein Arbeitsspeicher."""
    if re.match(r"\s*(?:GDDR|VRAM|Grafik)", t[ende:ende + 12], re.I):
        return True
    return bool(re.search(r"(?:RTX|GTX|RX|Radeon|GeForce|Quadro|Arc)\s*[A-Z]?\s*\d{3,4}\s*(?:Ti|XT|GRE|SUPER|M|S)?\s*[,/-]?\s*$", t[max(0, start - 25):start], re.I))


def ram(t: str) -> str:
    """Arbeitsspeicher in GB: zuerst ausdrücklich („16GB RAM“, „RAM 16 GB“, „16GB DDR5“), sonst die erste kleine GB-Angabe,
    die nicht zu SSD, Festplatte oder Grafikkarte gehört."""
    # Kit zuerst: „2x 16 GB RAM“ sind 32 GB, nicht 16
    for muster in (r"(?<!\d)(\d)\s*[x×]\s*(\d{1,2})\s*GB\b(?!\s*(?:GDDR|SSD|NVMe))", r"(\d{1,3})\s*GB\s*(?:RAM|DDR\d|LPDDR\d\w*|Arbeitsspeicher|Hauptspeicher)\b",
                   r"(?:RAM|Arbeitsspeicher|Hauptspeicher)\s*:?\s*(\d{1,3})\s*GB\b"):
        m = re.search(muster, t, re.I)
        if m:
            wert = int(m.group(1)) * int(m.group(2)) if m.re.groups == 2 else int(m.group(1))
            if wert in RAM_GROESSEN:
                return f"{wert} GB"
    for m in re.finditer(r"(?<![\d.,x×])(\d{1,3})\s*GB\b", t, re.I):
        wert = int(m.group(1))
        danach = t[m.end():m.end() + 16]
        if wert > 64 or wert not in RAM_GROESSEN or re.match(r"\s*(?:PCIe\s*|NVMe\s*|M\.2\s*)*(?:SSD|HDD|eMMC|NVMe|Flash|Festplatte|UFS)", danach, re.I):
            continue
        if re.search(r"(?:SSD|HDD|eMMC)\s*:?\s*$", t[max(0, m.start() - 6):m.start()], re.I) or _ist_gpu_speicher(t, m.start(), m.end()):
            continue
        return f"{wert} GB"
    return ""


def _groesse(wert: float, einheit: str) -> tuple:
    gb = wert * 1000 if einheit == "TB" else wert
    if gb >= 1000 and round(gb) in (1000, 1024, 2000, 2048, 3000, 4000, 4096, 8000, 8192):
        tb = round(gb / 1000) if round(gb) % 1000 == 0 else round(gb) // 1024
        return f"{tb} TB", tb * 1000
    if einheit == "TB":
        return f"{wert:g} TB".replace(".", ","), int(gb)
    return f"{int(wert)} GB", int(wert)


def ssd(t: str) -> str:
    return ssd_mit_position(t)[0]


# Größen, die es bei SSDs gibt; alles andere (Anschluss, Modellnummer, Lesefehler) wird nicht übernommen
SSD_GB = {16, 32, 64, 120, 128, 180, 192, 200, 240, 250, 256, 275, 300, 320, 400, 480, 500, 512, 525, 600, 640, 750, 800, 960, 1000, 1024,
          1920, 2000, 2048, 3840, 4000, 4096, 7680, 8000, 8192}
SSD_TB = {0.5, 1, 1.5, 1.6, 1.92, 2, 3, 3.2, 3.84, 4, 6.4, 7.68, 8}
_ANGABE = r"(?<![\d.])(\d[.,]\d{1,2}|\d{1,4})\s*(GB|TB)"
_BUS = r"\s*(?:PCIe\s*|NVMe\s*|M\.2\s*)*(?:SSD|NVMe)\b"


def _ssd_groesse(wert: float, einheit: str):
    return _groesse(wert, einheit) if wert in (SSD_TB if einheit == "TB" else SSD_GB) else None


def ssd_mit_position(t: str) -> tuple:
    """SSD-Größe: ausdrücklich („512GB SSD“, „SSD 1TB“, „512 SSD“), sonst eine große Angabe ab 120 GB bzw. in TB, die keine Festplatte ist.
    Nur übliche SSD-Größen; was nicht sicher ablesbar ist, fehlt."""
    t = re.sub(r"(?<=[A-Za-z]\d),(?=\d)", ", ", t)  # „DDR4,1TB“ ist DDR4 und 1 TB, nicht 4,1 TB
    for muster in (_ANGABE + _BUS, r"\bSSD\s*:?\s*" + _ANGABE + r"\b"):
        for m in re.finditer(muster, t, re.I):
            if m.group(2).upper() == "GB" and _zahl(m.group(1)) < 120 and re.match(r"\s*:?\s*\d+(?:[.,]\d+)?\s*(?:GB|TB)\b", t[m.end():], re.I):
                continue  # „16GB SSD 512GB“: die 16 GB sind der Arbeitsspeicher
            g = _ssd_groesse(_zahl(m.group(1)), m.group(2).upper())
            if g:
                return g
    # Ohne Einheit („512 SSD“, „1 SSD“). Anschluss-Angaben sind keine Größe: „PCIe Gen4 x4 NVMe“ war sonst „4 TB“ und
    # „M.2 NVMe“ „2 TB“ (Meldung des Nutzers 21.12.2026)
    for m in re.finditer(r"(?<![\w.,×-])(\d+)" + _BUS, t, re.I):
        wert = int(m.group(1))
        if re.search(r"(?:Gen|PCI-?E(?:xpress)?|[x×])\s*\.?\s*$", t[max(0, m.start() - 12):m.start()], re.I):
            continue
        g = _ssd_groesse(wert, "TB") if wert <= 8 else _ssd_groesse(wert, "GB") if wert >= 120 else None
        if g:
            return g
    for m in re.finditer(r"(?<![x×])" + _ANGABE + r"\b", t, re.I):
        wert, einheit = _zahl(m.group(1)), m.group(2).upper()
        if re.match(r"\s*(?:HDD|Festplatte|SATA\s*HDD|eMMC)", t[m.end():m.end() + 14], re.I):
            continue
        if einheit == "TB" or wert >= 120:
            g = _ssd_groesse(wert, einheit)
            if g:
                return g
    return "", 0


def grafik(t: str, notebook: bool = True) -> str:
    """Grafikkarte als Chip („RTX 5060“, „RX 9070 XT“, „GeForce MX550“); bei Notebooks „Onboard-Grafik“ nur, wenn die Bezeichnung
    die eingebaute Grafik nennt."""
    m = _GPU.search(t)
    if m:
        return " ".join(x for x in (m.group(1).upper(), m.group(2), _GPU_ZUSATZ.get((m.group(3) or "").upper(), "")) if x)
    m = re.search(r"\bMX\s*(\d{3})\b", t, re.I)
    if m:
        return f"GeForce MX{m.group(1)}"
    if notebook and re.search(r"\bIris\b|UHD\s*Graphics|Intel\s+(?:Arc\s+)?Graphics|Radeon\s+(?:Graphics|Vega|\d{3}M)\b|onboard|integriert", t, re.I):
        return ONBOARD
    return ""


def betriebssystem(t: str) -> str:
    if re.search(r"\bnOS\b|ohne\s*(?:Betriebssystem|OS|Windows)\b|\bno\s*OS\b|\bw/o\s*OS\b|\bFree\s*DOS\b|(?<![\w-])DOS\b", t, re.I):
        return OHNE_OS
    m = re.search(r"(?<![A-Za-z])(?:Win(?:dows)?|W)\s*-?\s*(10|11)(?!\d)\s*-?\s*(Pro(?:fessional)?|Home|Education|Enterprise|H|P)?(?![a-z])", t, re.I)
    if not m:
        return ""
    stufe = (m.group(2) or "").lower()
    stufe = {"pro": "Pro", "professional": "Pro", "p": "Pro", "home": "Home", "h": "Home"}.get(stufe, stufe.title())
    return f"Windows {m.group(1)} {stufe}".strip()


def office(t: str) -> str:
    return MIT_OFFICE if re.search(r"\bOffice\b|Microsoft\s*365|\bM365\b", t, re.I) else OHNE_OFFICE


def display(t: str) -> tuple:
    """Displaygröße in Stufen; Rückgabe (Stufe, Position) oder ("", 0)."""
    m = re.search(r"(?<![\d.,])(\d{2}(?:[.,]\d{1,2})?)\s*(?:\"|”|“|″|''|-?\s*Zoll\b|\s?Inch\b|in\b)", t, re.I)
    if not m:
        return "", 0
    zoll = _zahl(m.group(1))
    if not 10 <= zoll <= 21:
        return "", 0
    for grenze, name, position in DISPLAY_STUFEN:
        if zoll < grenze:
            return name, position
    return "", 0


# -- Werte eines Artikels -----------------------------------------------------------------------------

def _text(*teile) -> str:
    return " ".join(" ".join(strip_tags(t or "").split()) for t in teile if t)


def aus_text(text: str) -> dict:
    """Alle Merkmale aus einer Bezeichnung (Notebook, Katalogartikel). Rückgabe {schlüssel: (wert, position)}."""
    werte = {"cpu": (cpu(text), 0), "ram": (ram(text), 0), "ssd": ssd_mit_position(text), "grafik": (grafik(text), 0),
             "os": (betriebssystem(text), 0), "office": (office(text), 0), "display": display(text)}
    if werte["ram"][0]:
        werte["ram"] = (werte["ram"][0], int(werte["ram"][0].split()[0]))
    if not (werte["cpu"][0] or werte["ram"][0]):  # kein Rechner (Stift, Tasche, Tablet ohne Angaben): keine Merkmale
        return {}
    return {k: v for k, v in werte.items() if v[0]}


def fuer_system(artikel) -> dict:
    """Merkmale eines PC-Systems aus seinen Teilen (je Platz der Vorlage)."""
    from apps.stammdaten.models import Systemplatz
    Art = Systemplatz.Art
    teile = {}
    for k in artikel.komponenten.all():
        art = k.platz.art if k.platz_id else ""
        bez = (k.preislistenartikel.bezeichnung if k.preislistenartikel_id else k.komponente.bezeichnung if k.komponente_id else "") or ""
        teile.setdefault(art, []).append((bez, k.menge))
    def text(art):
        return " ".join(b for b, _ in teile.get(art, []))
    werte = {}
    if teile.get(Art.CPU):
        werte["cpu"] = (cpu(text(Art.CPU)), 0)
    if teile.get(Art.RAM):
        from apps.stammdaten.systeme import _gb
        summe = 0
        for bez, menge in teile[Art.RAM]:
            g = _gb(bez)
            if g.upper().endswith("GB"):
                summe += int(float(g[:-2].replace(",", "."))) * int(menge or 1)
        if summe in RAM_GROESSEN:
            werte["ram"] = (f"{summe} GB", summe)
    if teile.get(Art.SSD):
        werte["ssd"] = ssd_mit_position(text(Art.SSD) + " SSD" if not re.search(r"SSD|NVMe", text(Art.SSD), re.I) else text(Art.SSD))
    werte["grafik"] = (grafik(text(Art.GPU), notebook=False) or (ONBOARD if not teile.get(Art.GPU) else ""), 0)
    werte["os"] = (betriebssystem(text(Art.OS)) if teile.get(Art.OS) else OHNE_OS, 0)
    alles = " ".join(text(a) for a in (Art.OFFICE, Art.OS, Art.SONSTIGES))
    werte["office"] = (MIT_OFFICE if teile.get(Art.OFFICE) or office(alles) == MIT_OFFICE else OHNE_OFFICE, 0)
    return {k: v for k, v in werte.items() if v[0]}


def fuer_artikel(artikel) -> dict:
    if artikel.typ == "G" and hasattr(artikel, "systemvorlage") and any(k.platz_id for k in artikel.komponenten.all()):
        return fuer_system(artikel)
    return aus_text(_text(artikel.bezeichnung, artikel.bezeichnung_erweitert))


# -- Bereich und Senden ------------------------------------------------------------------------------

def bereich(shop, cache=None) -> set:
    """IDs der Kategorien mit Filtermerkmalen samt aller Unterkategorien (einmal je Lauf)."""
    if cache is not None and "merkmal_bereich" in cache:
        return cache["merkmal_bereich"]
    from apps.stammdaten.models import Kategorie
    kinder = {}
    for pk, eltern in Kategorie.objects.values_list("pk", "eltern_id"):
        kinder.setdefault(eltern, []).append(pk)
    offen, ids = list(shop.filter_kategorien.values_list("pk", flat=True)), set()
    while offen:
        pk = offen.pop()
        if pk not in ids:
            ids.add(pk)
            offen.extend(kinder.get(pk, []))
    if cache is not None:
        cache["merkmal_bereich"] = ids
    return ids


def artikel_im_bereich(shop, artikel, cache=None) -> bool:
    ids = bereich(shop, cache)
    if not ids:
        return False
    return artikel.kategorie_id in ids or any(k.pk in ids for k in artikel.weitere_kategorien.all())


def gruppe_id(shop, schluessel) -> str:
    from .services import feste_id
    return feste_id(shop, "filtergruppe", schluessel)


def option_id(shop, schluessel, wert) -> str:
    from .services import feste_id
    return feste_id(shop, "filteroption", f"{schluessel}/{wert.casefold()}")


def option_ids(shop, werte: dict) -> list:
    return [option_id(shop, k, werte[k][0]) for k in GRUPPEN if k in werte]


def gruppen_senden(shop, client, werte: dict, cache: dict):
    """Eigenschaften und Optionen im Shop anlegen, die in diesem Lauf noch nicht gesendet wurden (Upsert mit festen IDs)."""
    schon = cache.setdefault("merkmal_optionen", set())
    payload = []
    for k in GRUPPEN:
        if k not in werte:
            continue
        wert, position = werte[k]
        oid = option_id(shop, k, wert)
        if oid in schon:
            continue
        option = {"id": oid, "name": wert}
        if k in NACH_POSITION:
            option["position"] = int(position)
        payload.append({"id": gruppe_id(shop, k), "name": GRUPPEN[k], "displayType": "text", "filterable": True,
                        "visibleOnProductDetailPage": True, "sortingType": "position" if k in NACH_POSITION else "alphanumeric",
                        "options": [option]})
        schon.add(oid)
    if payload:
        client.eigenschaften_schreiben(payload)


def entfernen(client, produkt_id, alt: list, neu: list):
    """Nur die Optionen lösen, die WaWOK selbst gesetzt hat und die nicht mehr gelten; im Shop gepflegte bleiben."""
    for oid in alt:
        if oid not in neu:
            client.eigenschaft_entfernen(produkt_id, oid)
