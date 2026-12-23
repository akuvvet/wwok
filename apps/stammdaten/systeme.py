"""
Komplettsysteme aus Preislistenartikeln (Entscheidung des Nutzers 11.12.2026, Version 0.62.0).

Eine Systemvorlage (Verwaltung → PC-Systeme) legt je Platz (Gehäuse, Netzteil, Mainboard, CPU, Kühler, RAM, SSD, Grafikkarte,
Betriebssystem) fest, welche Preislistenartikel (Typ P) in Frage kommen. Daraus entsteht ein G-Artikel, dessen Komponenten direkt
die Preislistenartikel sind – ein eigener Artikel (A) entsteht wie immer erst im Wareneingang.

- Ein gewählter Artikel bleibt, solange er die Kriterien erfüllt (Bestand beim Lieferanten, EK-Spanne, Stichwörter …).
  Fällt er heraus, kommt automatisch der günstigste passende Ersatz; jeder Wechsel steht im Protokoll.
- „fest“: nie tauschen (z. B. Gehäuse wegen der Shopbilder); fällt er aus, geht das System offline.
- „möglichst alles von einem Lieferanten“: Unter den neu zu wählenden Plätzen gewinnt der Lieferant, der zusammen mit den schon
  gewählten Teilen die meisten Plätze abdeckt (bei Gleichstand der günstigere); was er nicht hat, kommt vom günstigsten anderen.
- Ohne Platz Grafikkarte braucht die CPU eine eingebaute Grafik: Modelle mit „F“/„KF“ (z. B. 7500F, 14400F) fallen weg.
- Plätze mit eigenem Artikel (Typ A, z. B. Windows oder Office aus dem Sortiment, Wunsch des Nutzers 12.12.2026) nehmen immer diesen
  Artikel; Kriterien und Tausch entfallen, EK wie am Artikel, Bestand im Shop wie bei jeder Gruppe aus dem Lager.
- Findet sich für einen Platz nichts oder liegt die Summe über dem EK-Budget, geht das System offline (die bisherigen Teile bleiben stehen).
- Preis: Summe der Preislisten-EK mit Aufschlag, Marge oder Pauschale, dazu eigene Artikel (Windows …) mit ihrem VK1 und der VK1 der
  Montage-Leistung (Entscheidung des Nutzers 17.12.2026); ,99-Rundung wie unter
  Globale Aufschläge. Der Preis steht fest in VK1 bis VK3.
"""
import re
from collections import Counter
from decimal import Decimal

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import (Artikel, Artikeltyp, GruppenKomponente, PreisVorgabe, Preislistenartikel, Stammnummer, Steuersatz,
                     Systemplatz, Systemvorlage, Systemwechsel)

OHNE_GRAFIK = re.compile(  # CPUs ohne eingebaute Grafik: F/KF-Modelle (7500F, 8400F, 14400F, 14600KF) und Ryzen 1000–5000 ohne „G“
    r"\d{3,5}K?F\b|\bRyzen\s+\d\s+(?:PRO\s+)?[1-5]\d{3}(?:X3D|XT|X|T)?\b", re.IGNORECASE)
MAX_KANDIDATEN = 300
TRENNER = r"[/|,;–-]"


def kandidaten_qs(platz):
    """Preislistenartikel, die die Kriterien des Platzes erfüllen (ohne die CPU-Grafik-Regel)."""
    qs = Preislistenartikel.objects.filter(bestand__gte=platz.mindestbestand, ek__gt=0, lieferant__gesperrt=False)
    if platz.vorlage.lieferant_id:  # „nur Preisliste von“ (z. B. API, Wunsch des Nutzers 15.12.2026)
        qs = qs.filter(lieferant_id=platz.vorlage.lieferant_id)
    if platz.kategorien_liste:
        bedingung = Q()
        for k in platz.kategorien_liste:
            bedingung |= Q(kategorie__icontains=k)
        qs = qs.filter(bedingung)
    if platz.hersteller_liste:
        bedingung = Q()
        for h in platz.hersteller_liste:
            bedingung |= Q(hersteller__iexact=h)
        qs = qs.filter(bedingung)
    for wort in platz.stichwoerter_liste:
        qs = qs.filter(bezeichnung__icontains=wort)
    for wort in platz.ausschluss_liste:
        qs = qs.exclude(bezeichnung__icontains=wort)
    if platz.ek_min is not None:
        qs = qs.filter(ek__gte=platz.ek_min)
    if platz.ek_max is not None:
        qs = qs.filter(ek__lte=platz.ek_max)
    return qs


def _cpu_ohne_grafik(platz, ohne_gpu: bool, p) -> bool:
    return ohne_gpu and platz.art == Systemplatz.Art.CPU and bool(OHNE_GRAFIK.search(p.bezeichnung))


def kandidaten(platz, ohne_gpu: bool) -> list:
    """Passende Preislistenartikel, günstigster zuerst."""
    liste = kandidaten_qs(platz).select_related("lieferant").order_by("ek", "pk")[:MAX_KANDIDATEN]
    return [p for p in liste if not _cpu_ohne_grafik(platz, ohne_gpu, p)]


def passt(platz, p, ohne_gpu: bool) -> bool:
    if p is None:
        return False
    if platz.fest:  # fest: nur lieferbar muss er sein (und vom vorgegebenen Lieferanten kommen)
        return ((p.bestand or 0) >= platz.mindestbestand and not p.lieferant.gesperrt
                and (not platz.vorlage.lieferant_id or p.lieferant_id == platz.vorlage.lieferant_id))
    return not _cpu_ohne_grafik(platz, ohne_gpu, p) and kandidaten_qs(platz).filter(pk=p.pk).exists()


def _lieferant_waehlen(offen: dict, behalten: list):
    """offen: platz_id → Kandidatenliste. Lieferant, der mit den behaltenen Teilen die meisten Plätze abdeckt; Gleichstand: günstiger."""
    schon = Counter(p.lieferant_id for p in behalten)
    bewertung = {}
    for liste in offen.values():
        guenstigst = {}
        for p in liste:
            guenstigst.setdefault(p.lieferant_id, p.ek)
        for lid, ek in guenstigst.items():
            anzahl, summe = bewertung.get(lid, (0, Decimal("0")))
            bewertung[lid] = (anzahl + 1, summe + ek)
    if not bewertung:
        return None
    return min(bewertung, key=lambda lid: (-(bewertung[lid][0] + schon[lid]), bewertung[lid][1], lid))


def kurzname(p) -> str:
    return (p.bezeichnung.split(",")[0].strip() or p.bezeichnung)[:60]


def _gb(text):
    """Größe in GB/TB („500GB“, „1TB“); ein Kit „2x8GB“ zählt zusammen, wenn keine Gesamtgröße dasteht."""
    m = re.search(r"(?<![x×\d])(\d+(?:[.,]\d+)?)\s*(GB|TB)\b", text, re.I)
    if m:
        return f"{m.group(1)}{m.group(2).upper()}"
    m = re.search(r"(\d+)\s*[x×]\s*(\d+)\s*GB\b", text, re.I)
    return f"{int(m.group(1)) * int(m.group(2))}GB" if m else ""


def _kurz_cpu(t):
    m = re.search(r"Ryzen\s+([3579])\b[^,]{0,25}?\b(\d{4}[A-Z0-9]*)\b", t, re.I)  # auch „Ryzen 3 Box 4 Core 3200G“
    if m:
        return f"AMD Ryzen {m.group(1)} {m.group(2).upper()}"
    m = re.search(r"Ultra\s+([3579])\s+(\d{3}\w*)(\s+Plus\b)?", t, re.I)
    if m:
        return f"Intel Core Ultra {m.group(1)} {m.group(2).upper()}{' Plus' if m.group(3) else ''}"
    m = re.search(r"\bi([3579])[\s-]+(\d{4,5}\w*)", t, re.I)
    return f"Intel Core i{m.group(1)}-{m.group(2).upper()}" if m else ""


def _kurz_ram(t):
    m = re.search(r"DDR(\d)", t, re.I)
    return f"DDR{m.group(1)} {_gb(t)}".strip() if m else ""


def _kurz_ssd(t):
    return f"SSD {_gb(t)}" if _gb(t) else ""


ZUSATZ = {"TI": "Ti", "SUPER": "SUPER", "XT": "XT", "GRE": "GRE"}


def _kurz_gpu(t):
    m = re.search(r"\b(RTX|GTX|RX)\s*-?\s*(\d{4})\s*-?\s*(Ti|XT|GRE|SUPER)?(?![a-z])", t, re.I)
    if m:
        chip, zahl, zus = m.group(1).upper(), m.group(2), m.group(3)
    else:
        m = re.search(r"(?<!\d)([2-9]0[5-9]0)\s*(Ti|XT|GRE|SUPER)?(?![a-z\d])", t, re.I)
        if not m:
            return ""
        zahl, zus = m.group(1), m.group(2)
        chip = "RX" if re.search(r"Radeon|\bRX", t, re.I) or zahl[0] in "6789" else "RTX"
    teile = [chip, zahl, ZUSATZ.get((zus or "").upper(), "")]
    speicher = re.search(r"(?<![x×\d])(\d+)\s*GB\b", t, re.I)
    if speicher:
        teile.append(f"{speicher.group(1)}GB")
    return " ".join(x for x in teile if x)


def _kurz_os(t):
    m = re.search(r"Win(?:dows)?\s*(\d+)\s*(Pro|Professional|Home|Education|Enterprise)?", t, re.I)
    if not m:
        return ""
    stufe = {"professional": "Pro", "pro": "Pro"}.get((m.group(2) or "").lower(), (m.group(2) or "").title())
    return f"Win {m.group(1)} {stufe}".strip()


def _kurz_office(t):
    return "Office" if re.search(r"Office|Microsoft 365|M365", t, re.I) else ""


KURZFORM = {"CPU": _kurz_cpu, "RAM": _kurz_ram, "SSD": _kurz_ssd, "GPU": _kurz_gpu, "OS": _kurz_os, "OFFICE": _kurz_office}


def kurzform(art: str, p) -> str:
    """Kurzform eines Teils für den Namen (Wunsch des Nutzers 16.12.2026): „AMD Ryzen 5 5500“, „DDR4 16GB“, „SSD 500GB“,
    „RTX 5060 8GB“, „Win 11 Pro“, „Office“. Lässt sich nichts ablesen, steht der Anfang der Bezeichnung da."""
    f = KURZFORM.get(art)
    return (f(p.bezeichnung or "") if f else "") or kurzname(p)


def bezeichnung(vorlage, wahl: dict) -> str:
    """Bezeichnung aus dem Muster; leere Platzhalter entfallen samt Trenner. {CPU} = Anfang der Bezeichnung, {CPU_KURZ} = Kurzform."""
    werte = {"name": vorlage.name, **{art: kurzname(p) for art, p in wahl.items() if p is not None},
             **{f"{art}_KURZ": kurzform(art, p) for art, p in wahl.items() if p is not None}}
    leer = "\x00"
    text = re.sub(r"\{(\w+)\}", lambda m: werte.get(m.group(1), leer), vorlage.namensmuster or "{name}")
    text = re.sub(rf"\s*{TRENNER}\s*{leer}", "", text)
    text = re.sub(rf"{leer}\s*{TRENNER}\s*", "", text)
    text = text.replace(leer, "")
    text = re.sub(rf"\s*{TRENNER}\s*$", "", text)
    text = re.sub(r"\s{2,}", " ", text).strip(" :")
    return (text or vorlage.name)[:255]


def regel_vk(vorlage, ek: Decimal, ek_summe: Decimal = None, stufe: int = 1) -> Decimal:
    """VK einer Preisstufe für einen EK (ungerundet): eigener Aufschlag der Stufe, sonst die Regel der Vorlage
    (Wunsch des Nutzers 23.12.2026). Pauschale: anteilig nach EK an ek_summe (Anzeige je Teil)."""
    eigener = getattr(vorlage, f"aufschlag_vk{stufe}")
    if eigener is not None:
        return ek * (100 + eigener) / 100
    w = vorlage.preiswert or Decimal("0")
    if vorlage.preisart == Systemvorlage.Preisart.MARGE:
        return ek / (1 - w / 100)
    if vorlage.preisart == Systemvorlage.Preisart.PAUSCHAL:
        return ek + (w * ek / ek_summe if ek_summe else w)
    return ek * (100 + w) / 100


def preis(vorlage, ek_ware: Decimal, vk_eigen: Decimal = Decimal("0"), stufe: int = 1):
    """Netto-VK des Systems (Preisstufe 1–3) oder None ohne EK. Regel (Marge/Aufschlag/Pauschale) nur auf die Preislistenteile (ek_ware);
    eigene Artikel (z. B. Windows) zählen mit ihrem eigenen VK1 (vk_eigen, Entscheidung des Nutzers 17.12.2026), dazu die Montage."""
    if ek_ware is None or (ek_ware <= 0 and not vk_eigen):
        return None
    vk = (regel_vk(vorlage, ek_ware, stufe=stufe) if ek_ware > 0 else Decimal("0")) + vk_eigen
    if vorlage.montage_id and vorlage.montage.vk1 is not None:
        vk += vorlage.montage.vk1
    from .preise import runden
    vorgabe = PreisVorgabe.objects.first()
    return runden(vk, bool(vorgabe and vorgabe.rundung_99))


def _artikel_anlegen(vorlage):
    steuersatz = Steuersatz.standard()
    if steuersatz is None:
        raise ValueError("Kein Steuersatz angelegt.")
    a = Artikel.objects.create(nummer=Stammnummer.naechste(Stammnummer.Art.GRUPPE), typ=Artikeltyp.G, bezeichnung=vorlage.name[:255],
                               kategorie=vorlage.kategorie, steuersatz=steuersatz, online=False)
    vorlage.artikel = a
    vorlage.save(update_fields=["artikel"])
    return a


def _merken(vorlage, platz_text, alt, neu, grund):
    Systemwechsel.objects.create(vorlage=vorlage, platz=platz_text, alt=(str(alt) if alt else "")[:300], neu=(str(neu) if neu else "")[:300],
                                 grund=grund[:200])


def zusammenstellen(vorlage, neu_waehlen: bool = False) -> dict:
    """Stellt das System zusammen bzw. prüft es. neu_waehlen: alle nicht festen Plätze neu nach dem günstigsten Angebot.
    Rückgabe: {"vollstaendig", "meldung", "wechsel": Anzahl, "ek", "vk"}."""
    with transaction.atomic():
        vorlage = Systemvorlage.objects.select_for_update().select_related("montage", "kategorie", "artikel").get(pk=vorlage.pk)
        if not vorlage.aktiv:
            return abschalten(vorlage)
        alle_plaetze = list(vorlage.plaetze.filter(aktiv=True).select_related("artikel"))
        plaetze = [p for p in alle_plaetze if not p.artikel_id]  # Preislistenplätze
        eigene = [p for p in alle_plaetze if p.artikel_id]  # fester A-Artikel (Software)
        ohne_kriterien = [p.get_art_display() for p in plaetze if not p.kategorien_liste and not p.stichwoerter_liste]
        if ohne_kriterien or not alle_plaetze:  # ohne Kategorie oder Stichwort träfe jeder Preislistenartikel
            meldung = ("Kriterien fehlen (Kategorie oder Pflicht-Stichwort): " + ", ".join(ohne_kriterien)) if alle_plaetze \
                else "keine Plätze eingeschaltet"
            if vorlage.artikel_id and vorlage.artikel.online:
                vorlage.artikel.online = False
                vorlage.artikel.save(update_fields=["online"])
            vorlage.vollstaendig, vorlage.meldung, vorlage.letzter_lauf = False, meldung[:500], timezone.now()
            vorlage.save(update_fields=["vollstaendig", "meldung", "letzter_lauf"])
            return {"vollstaendig": False, "meldung": meldung, "wechsel": 0, "ek": None, "vk": None}
        artikel = vorlage.artikel or _artikel_anlegen(vorlage)
        ohne_gpu = not any(p.art == Systemplatz.Art.GPU for p in alle_plaetze)
        bisher = {k.platz_id: k for k in artikel.komponenten.filter(platz__isnull=False, preislistenartikel__isnull=False)
                  .select_related("preislistenartikel__lieferant")}
        wahl, offen, fehlt, gruende = {}, {}, [], {}
        for platz in plaetze:
            k = bisher.get(platz.pk)
            alt = k.preislistenartikel if k else None
            if alt is not None and passt(platz, alt, ohne_gpu) and (platz.fest or not neu_waehlen):
                wahl[platz.pk] = alt
                continue
            if alt is not None and platz.fest:
                fehlt.append(f"{platz.get_art_display()} (fest) nicht lieferbar")
                wahl[platz.pk] = alt
                continue
            gruende[platz.pk] = "neu gewählt" if alt is None else ("neu zusammengestellt" if neu_waehlen and passt(platz, alt, ohne_gpu)
                                                                   else "nicht mehr lieferbar oder passt nicht mehr")
            offen[platz.pk] = kandidaten(platz, ohne_gpu)
        vergeben = {p.pk for p in wahl.values()}
        for pid in offen:
            offen[pid] = [p for p in offen[pid] if p.pk not in vergeben]
        lieferant = _lieferant_waehlen(offen, list(wahl.values())) if vorlage.ein_lieferant else None
        for platz in plaetze:
            if platz.pk not in offen:
                continue
            liste = [p for p in offen[platz.pk] if p.pk not in vergeben]
            neu = next((p for p in liste if p.lieferant_id == lieferant), None) if lieferant else None
            neu = neu or (liste[0] if liste else None)
            alt = bisher[platz.pk].preislistenartikel if platz.pk in bisher else None
            if neu is None:
                fehlt.append(f"{platz.get_art_display()}: kein passender Artikel")
                wahl[platz.pk] = alt  # bleibt stehen, das System ist aber offline
                if alt is not None:
                    vergeben.add(alt.pk)
                continue
            wahl[platz.pk] = neu
            vergeben.add(neu.pk)
            if alt is None or alt.pk != neu.pk:
                _merken(vorlage, platz.get_art_display(), alt, neu, gruende.get(platz.pk, ""))
        # eigene Artikel (Typ A): immer dieser Artikel; ein Wechsel (anderer Artikel oder vorher Preislistenartikel) steht im Protokoll
        vorhanden = list(artikel.komponenten.select_related("komponente", "preislistenartikel"))
        ek_eigen, vk_eigen = Decimal("0"), Decimal("0")
        from .preise import stufenpreis
        for platz in eigene:
            a = platz.artikel
            if not any(k.platz_id == platz.pk and k.komponente_id == a.pk for k in vorhanden):
                vorher = next((k for k in vorhanden if k.platz_id == platz.pk), None)
                _merken(vorlage, platz.get_art_display(), vorher.preislistenartikel or vorher.komponente if vorher else None,
                        f"{a.nummer} – {a.bezeichnung}", "eigener Artikel (Typ A)")
            ek = a.ek_errechnet
            if ek is None:
                fehlt.append(f"{platz.get_art_display()}: {a.nummer} ohne EK")
            else:
                ek_eigen += ek * platz.menge
            vk_a = stufenpreis(a, 1)
            if vk_a is None:
                fehlt.append(f"{platz.get_art_display()}: {a.nummer} ohne VK")
            else:
                vk_eigen += vk_a * platz.menge
            if a.nicht_aktiv:
                fehlt.append(f"{platz.get_art_display()}: {a.nummer} ist inaktiv")
        # Komponenten schreiben: nur Änderungen, damit das Änderungsprotokoll stimmt
        soll = []
        for nr, platz in enumerate(alle_plaetze, start=1):
            if platz.artikel_id:
                soll.append(("a", platz.artikel_id, platz, Decimal(platz.menge), nr))
                continue
            p = wahl.get(platz.pk)
            if p is not None:
                soll.append(("p", p.pk, platz, Decimal(platz.menge), nr))
        if vorlage.montage_id:
            soll.append(("a", vorlage.montage_id, None, Decimal("1"), len(alle_plaetze) + 1))
        wechsel = 0
        for art, pk, platz, menge, nr in soll:
            k = next((k for k in vorhanden if (k.preislistenartikel_id if art == "p" else k.komponente_id) == pk
                      and (art == "p" or k.platz_id == (platz.pk if platz else None))), None)
            if k is None:
                GruppenKomponente.objects.create(gruppe=artikel, preislistenartikel_id=pk if art == "p" else None,
                                                 komponente_id=pk if art == "a" else None, platz=platz, menge=menge, reihenfolge=nr)
                wechsel += 1
                continue
            vorhanden.remove(k)
            if k.menge != menge or k.reihenfolge != nr or k.platz_id != (platz.pk if platz else None):
                k.menge, k.reihenfolge, k.platz = menge, nr, platz
                k.save()
        for k in vorhanden:
            if not k.platz_id and not k.preislistenartikel_id:  # von Hand in der Artikelmaske ergänzt: die Vorlage verwaltet den Artikel
                _merken(vorlage, "Komponente", f"{k.komponente.nummer} – {k.komponente.bezeichnung}", None,
                        "nicht in der Vorlage – entfernt (Systemartikel werden über die Vorlage gepflegt)")
            k.delete()
            wechsel += 1
        # EK, Preis, Bezeichnung, online
        ek_teile = sum((wahl[pl.pk].ek * pl.menge for pl in plaetze if wahl.get(pl.pk) is not None), Decimal("0"))
        ek_ware = ek_teile + ek_eigen
        if vorlage.ek_budget is not None and ek_ware > vorlage.ek_budget:
            fehlt.append(f"EK {ek_ware:.2f} € über Budget {vorlage.ek_budget:.2f} €")
        vks = [preis(vorlage, ek_teile, vk_eigen, stufe) if not fehlt else None for stufe in (1, 2, 3)]
        vk = vks[0]
        vollstaendig = not fehlt
        name = bezeichnung(vorlage, {pl.art: (pl.artikel if pl.artikel_id else wahl.get(pl.pk)) for pl in alle_plaetze})
        geaendert = []
        for feld, wert in (("bezeichnung", name), ("online", vollstaendig and vorlage.im_shop),
                           *((("kategorie_id", vorlage.kategorie_id),) if vorlage.kategorie_id else ()),
                           *((("vk1", vks[0]), ("vk2", vks[1]), ("vk3", vks[2])) if vk is not None else ())):
            if getattr(artikel, feld) != wert:
                setattr(artikel, feld, wert)
                geaendert.append(feld.removesuffix("_id"))
        if geaendert:
            artikel.save(update_fields=geaendert)
        if vorlage.montage_id and vorlage.montage.vk1 is None:
            fehlt_hinweis = " · Montage ohne VK1 (zählt nicht im Preis)"
        else:
            fehlt_hinweis = ""
        meldung = ("vollständig" if vollstaendig else "offline: " + "; ".join(fehlt)) + f" · EK {ek_ware:.2f} €" + \
                  ("" if vk is None else f" · VK {vk:.2f} € netto" if len(set(vks)) == 1
                   else " · VK1–VK3 " + " / ".join(f"{x:.2f}" for x in vks) + " € netto") + fehlt_hinweis
        vorlage.vollstaendig, vorlage.meldung, vorlage.letzter_lauf = vollstaendig, meldung[:500], timezone.now()
        vorlage.save(update_fields=["vollstaendig", "meldung", "letzter_lauf"])
        return {"vollstaendig": vollstaendig, "meldung": meldung, "wechsel": wechsel, "ek": ek_ware, "vk": vk}


def abschalten(vorlage) -> dict:
    """Vorlage aus: Systemartikel offline, Komponenten bleiben."""
    if vorlage.artikel_id and vorlage.artikel.online:
        vorlage.artikel.online = False
        vorlage.artikel.save(update_fields=["online"])
    vorlage.vollstaendig, vorlage.meldung, vorlage.letzter_lauf = False, "Vorlage aus – offline", timezone.now()
    vorlage.save(update_fields=["vollstaendig", "meldung", "letzter_lauf"])
    return {"vollstaendig": False, "meldung": vorlage.meldung, "wechsel": 0, "ek": None, "vk": None}


def alle_zusammenstellen(vorlagen=None) -> list:
    """Alle Vorlagen prüfen (nach dem Preislistenimport und im Shop-Takt); ein Fehler hält die anderen nicht auf."""
    ergebnis = []
    for v in (vorlagen if vorlagen is not None else Systemvorlage.objects.all()):
        try:
            ergebnis.append((v, zusammenstellen(v)))
        except Exception as fehler:  # noqa: BLE001 – Meldung an der Vorlage, der Lauf geht weiter
            Systemvorlage.objects.filter(pk=v.pk).update(meldung=f"Fehler: {fehler}"[:500], letzter_lauf=timezone.now(), vollstaendig=False)
            if v.artikel_id:  # im Zweifel nicht verkaufen
                Artikel.objects.filter(pk=v.artikel_id).update(online=False)
            ergebnis.append((v, {"vollstaendig": False, "meldung": f"Fehler: {fehler}", "wechsel": 0, "ek": None, "vk": None}))
    return ergebnis


def lieferbar(gruppe):
    """Wie viele Systeme die Lieferanten mit ihrem Bestand abdecken (nur P-Komponenten); None ohne P-Komponente."""
    mengen = []
    for k in gruppe.komponenten.filter(preislistenartikel__isnull=False).select_related("preislistenartikel"):
        if k.menge:
            mengen.append((Decimal(k.preislistenartikel.bestand or 0) / k.menge).to_integral_value(rounding="ROUND_FLOOR"))
    return max(min(mengen), Decimal("0")) if mengen else None


# ---- Gehäuseauswahl im Shop (Varianten, Version 0.62.23) ----------------------------------------------------------

def _listung(gehaeuse, vorlage, platz):
    """Günstigster lieferbarer Preislisteneintrag eines Gehäuseartikels; mit „nur Preisliste von“ zuerst bei diesem Lieferanten."""
    qs = gehaeuse.preislisteneintraege.filter(ek__gt=0, lieferant__gesperrt=False, bestand__gte=platz.mindestbestand).order_by("ek", "pk")
    if vorlage.lieferant_id:
        return qs.filter(lieferant_id=vorlage.lieferant_id).first() or qs.first()
    return qs.first()


def _gehaeuseplatz(gruppe):
    vorlage = Systemvorlage.objects.filter(artikel_id=gruppe.pk, aktiv=True).select_related("montage").first()
    if vorlage is None:
        return None, None
    platz = vorlage.plaetze.filter(art=Systemplatz.Art.GEHAEUSE, aktiv=True, wahlliste__isnull=False).select_related("wahlliste").first()
    return vorlage, platz


def _eigener_bestand(artikel, mandant=None) -> Decimal:
    """Lagerbestand eines eigenen Gehäuseartikels (Typ A) minus Reservierungen; ohne Mandant über alle Mandanten (Anzeige)."""
    from apps.lager.models import Lagerbewegung, reserviert
    if mandant is not None:
        from apps.lager.models import bestand
        return bestand(mandant, artikel) - reserviert(mandant, artikel)
    from django.db.models import Sum
    return Lagerbewegung.objects.filter(artikel=artikel).aggregate(s=Sum("menge"))["s"] or Decimal("0")


def varianten(gruppe, mandant=None) -> list:
    """Wählbare Gehäuse eines PC-Systems (Entscheidung des Nutzers 17.12.2026): erst das Standardgehäuse (schluessel „S“,
    Aufpreis 0), dann höchstens 6 Gehäuse der Auswahl, die das System teurer machen (nur Aufpreise), nach Preis.
    Preis wie beim Zusammenstellen: Gehäuse mit eigenem VK (Typ A, z. B. VK1) zählen mit diesem VK, sonst der EK aus der
    Preisliste (bzw. des Artikels) mit der Regel der Vorlage. Aufpreis = Systempreis mit dem Gehäuse − Systempreis mit dem Standard.
    Das gilt auch, wenn das Standardgehäuse ein eigener Artikel ist (Meldung des Nutzers 18.12.2026).
    Bestand = kleinster Lieferantenbestand der Teile mit diesem Gehäuse; führt kein Lieferant das Gehäuse, zählt der Lagerbestand
    des eigenen Gehäuseartikels. Leer ohne Auswahl oder ohne passendes Gehäuse."""
    from .models import MAX_WAHL
    from .preise import stufenpreis
    vorlage, platz = _gehaeuseplatz(gruppe)
    if platz is None:
        return []
    komps = list(gruppe.komponenten.select_related("preislistenartikel__artikel", "komponente"))
    std = next((k for k in komps if k.platz_id == platz.pk), None)
    if std is None or not std.menge:
        return []
    ek_teile = sum((k.preislistenartikel.ek * k.menge for k in komps if k.preislistenartikel_id), Decimal("0"))
    vk_eigen = sum(((stufenpreis(k.komponente, 1) or Decimal("0")) * k.menge for k in komps if k.komponente_id and k.platz_id),
                   Decimal("0"))
    basen = {stufe: preis(vorlage, ek_teile, vk_eigen, stufe) for stufe in (1, 2, 3)}
    basis = basen[1]
    if basis is None:
        return []
    if std.preislistenartikel_id:
        std_p, std_artikel = std.preislistenartikel, std.preislistenartikel.artikel
        ohne_std = (ek_teile - std_p.ek * std.menge, vk_eigen)
        std_name, std_bestand = (std_artikel.bezeichnung if std_artikel else kurzname(std_p)), std_p.bestand
    else:  # eigener Gehäuseartikel als Standard: zählt mit seinem VK, begrenzt den Bestand nicht (wie Windows)
        std_p, std_artikel = None, std.komponente
        ohne_std = (ek_teile, vk_eigen - (stufenpreis(std_artikel, 1) or Decimal("0")) * std.menge)
        std_name, std_bestand = std_artikel.bezeichnung, None
    rest = [k for k in komps if k.preislistenartikel_id and k.pk != std.pk and k.menge]

    def bestand_mit(menge_gehaeuse):
        mengen = [(Decimal(k.preislistenartikel.bestand or 0) / k.menge).to_integral_value(rounding="ROUND_FLOOR") for k in rest]
        if menge_gehaeuse is not None:
            mengen.append((Decimal(menge_gehaeuse or 0) / std.menge).to_integral_value(rounding="ROUND_FLOOR"))
        return max(min(mengen), Decimal("0")) if mengen else Decimal("0")

    standard = {"schluessel": "S", "gehaeuse": None, "listung": std_p, "aufpreis": Decimal("0"),
                "aufpreise": {1: Decimal("0"), 2: Decimal("0"), 3: Decimal("0")}, "bestand": bestand_mit(std_bestand),
                "name": std_name[:255], "bild_artikel": std_artikel}  # Bild der Standardvariante: das Standardgehäuse
    wahl = []
    for g in platz.wahlliste.artikel.order_by("nummer")[:MAX_WAHL]:
        if std_artikel is not None and g.pk == std_artikel.pk:
            continue
        p = _listung(g, vorlage, platz)
        if p is not None:
            menge = p.bestand
        else:  # kein Lieferant: eigener Lagerartikel mit Lagerbestand
            menge = _eigener_bestand(g, mandant)
            if menge < 1:
                continue
        ek_neu, vk_neu = ohne_std
        vk_g = stufenpreis(g, 1)
        if vk_g is not None:
            vk_neu = vk_neu + vk_g * std.menge
        else:
            ek = p.ek if p is not None else g.ek_errechnet
            if ek is None:
                continue
            ek_neu = ek_neu + ek * std.menge
        neu = preis(vorlage, ek_neu, vk_neu)
        aufpreis = (neu - basis) if neu is not None else Decimal("0")
        if aufpreis > 0:  # günstigere oder gleich teure Gehäuse: kein Abschlag (Entscheidung 17.12.2026)
            aufpreise = {stufe: max(preis(vorlage, ek_neu, vk_neu, stufe) - basen[stufe], Decimal("0")) for stufe in (1, 2, 3)}
            wahl.append({"schluessel": str(g.pk), "gehaeuse": g, "listung": p, "aufpreis": aufpreis, "aufpreise": aufpreise, "bestand": bestand_mit(menge),
                         "name": g.bezeichnung[:255]})
    wahl.sort(key=lambda v: (v["aufpreis"], v["name"]))
    return [standard, *wahl] if wahl else []


def gehaeuse_tausch(gruppe, gehaeuse) -> dict:
    """Für den Beleg einer Shop-Bestellung: {Komponente des Standardgehäuses: Ersatz}. Ersatz ist der Preislisteneintrag des
    gewählten Gehäuses (oder der Gehäuseartikel selbst, wenn gerade kein Lieferant ihn führt)."""
    vorlage, platz = _gehaeuseplatz(gruppe)
    if platz is None or gehaeuse is None:
        return {}
    std = gruppe.komponenten.filter(platz=platz).first()
    if std is None:
        return {}
    return {std.pk: _listung(gehaeuse, vorlage, platz) or gehaeuse}


# ---- Preisregel in der Artikelmaske (Reiter Preise, Wunsch des Nutzers 18.12.2026) -------------------------------------

def preisdaten(vorlage, gruppe) -> dict:
    """Werte für die Live-Berechnung des Systempreises in der Maske: EK der Preislistenteile, VK der eigenen Artikel, Montage,
    ,99-Rundung und der EK aller Teile (für den Gesamtaufschlag). Rechnet wie preis()."""
    from .preise import stufenpreis
    komps = list(gruppe.komponenten.select_related("preislistenartikel", "komponente"))
    ek_teile = sum((k.preislistenartikel.ek * k.menge for k in komps if k.preislistenartikel_id), Decimal("0"))
    vk_eigen = sum(((stufenpreis(k.komponente, 1) or Decimal("0")) * k.menge for k in komps if k.komponente_id and k.platz_id),
                   Decimal("0"))
    ek_eigen = sum(((k.komponente.ek_errechnet or Decimal("0")) * k.menge for k in komps if k.komponente_id and k.platz_id),
                   Decimal("0"))
    montage = vorlage.montage.vk1 if vorlage.montage_id and vorlage.montage.vk1 is not None else Decimal("0")
    vorgabe = PreisVorgabe.objects.first()
    return {"vorlage": vorlage, "arten": Systemvorlage.Preisart.choices, "ek_teile": f"{ek_teile:f}", "vk_eigen": f"{vk_eigen:f}",
            "montage": f"{montage:f}", "ek_gesamt": f"{ek_teile + ek_eigen:f}", "rund99": "1" if vorgabe and vorgabe.rundung_99 else "",
            "aufschlaege": [(stufe, getattr(vorlage, f"aufschlag_vk{stufe}")) for stufe in (1, 2, 3)]}


def regel_lesen(daten, vorlage):
    """Preisregel und eigene Aufschläge aus der Maske; Rückgabe {Feld der Vorlage: Wert} oder None ohne Eingabe;
    ValueError mit Text bei Fehlern. Leerer Aufschlag = None, dann gilt für diese Stufe die Preisregel."""
    art, text = (daten.get("sys_preisart") or "").strip(), (daten.get("sys_preiswert") or "").strip()
    if not art and not text:
        return None
    if art not in Systemvorlage.Preisart.values:
        raise ValueError("Preisregel: unbekannte Preisart.")
    try:
        wert = Decimal(text.replace(".", "").replace(",", ".") if "," in text else text)
    except (ArithmeticError, ValueError):
        raise ValueError("Preisregel: Wert ist keine Zahl.") from None
    if not wert.is_finite() or wert < 0 or (art == Systemvorlage.Preisart.MARGE and wert >= 100) or wert >= Decimal("100000"):
        raise ValueError("Preisregel: Wert nicht möglich (Marge unter 100 %, nicht negativ).")
    werte = {"preisart": art, "preiswert": wert.quantize(Decimal("0.01"))}
    for stufe in (1, 2, 3):
        name = f"sys_aufschlag_vk{stufe}"
        if name not in daten:
            continue
        text = (daten.get(name) or "").strip().removesuffix("%").strip()
        try:
            aufschlag = Decimal(text.replace(".", "").replace(",", ".") if "," in text else text) if text else None
        except (ArithmeticError, ValueError):
            raise ValueError(f"Aufschlag VK{stufe}: Wert ist keine Zahl.") from None
        if aufschlag is not None and (not aufschlag.is_finite() or not 0 <= aufschlag < 10000):
            raise ValueError(f"Aufschlag VK{stufe}: Wert nicht möglich (0 bis 9999,99 %).")
        werte[f"aufschlag_vk{stufe}"] = aufschlag.quantize(Decimal("0.01")) if aufschlag is not None else None
    return werte
