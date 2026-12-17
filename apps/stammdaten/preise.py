"""
Verkaufspreise (Pflichtenheft Abschnitt 7): Preisstufen VK1-VK3, Aufschlag auf den EK (global, je Kategorie,
je Artikel überschreibbar) und Kundensonderpreise.

Reihenfolge: Sonderpreis des Kunden -> fest eingetragener VK der Stufe -> EK + Aufschlag
(Artikel vor Kategorie [Unterkategorie vor Oberkategorie] vor global).
"""
from datetime import date
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from .models import Kundenpreis, PreisVorgabe, _ek_quelle

CENT = Decimal("0.01")


LADEN = object()  # „noch nicht geladen“ (None bedeutet: es gibt keine Vorgabe)


def aufschlag(artikel, stufe: int, vorgabe=LADEN):
    """Aufschlag in Prozent für die Preisstufe oder None, wenn nirgends einer hinterlegt ist.
    vorgabe: bereits geladene PreisVorgabe (spart die Abfrage in Listen)."""
    wert = getattr(artikel, f"aufschlag_vk{stufe}", None)
    if wert is not None:
        return wert
    kategorie, schutz = artikel.kategorie, 0
    while kategorie is not None and schutz < 10:  # Unterkategorie vor Oberkategorie
        wert = getattr(kategorie, f"aufschlag_vk{stufe}", None)
        if wert is not None:
            return wert
        kategorie, schutz = kategorie.eltern, schutz + 1
    if vorgabe is LADEN:
        vorgabe = PreisVorgabe.objects.first()
    return getattr(vorgabe, f"aufschlag_vk{stufe}", None) if vorgabe else None


def stufenpreis(artikel, stufe: int, vorgabe=LADEN, ek=LADEN):
    """Netto-VK der Stufe (fest eingetragen oder aus EK + Aufschlag); None, wenn nicht ermittelbar.
    Der VK gilt je Preiseinheit (Artikel.preiseinheit, z. B. je 100 Stück); der EK ist je Stück, deshalb wird der
    Aufschlags-VK mit der Preiseinheit multipliziert. Feste VK und Kundensonderpreise werden je Preiseinheit eingetragen."""
    fest = getattr(artikel, f"vk{stufe}", None)
    if fest is not None or artikel.typ == "L":  # die Kosten einer Leistung zählen nur für die Marge, nicht für den Preis
        return fest
    if vorgabe is LADEN:  # Listen übergeben Vorgabe und EK vorab geladen (eine Abfrage je Seite statt je Zeile)
        vorgabe = PreisVorgabe.objects.first()
    prozent = aufschlag(artikel, stufe, vorgabe)
    if ek is LADEN:
        ek = _ek_quelle(artikel, mit_kosten=False)[0]
    if prozent is not None and ek:
        einheit = Decimal(getattr(artikel, "preiseinheit", 1) or 1)
        return runden(mit_mindest(ek * einheit, prozent, vorgabe), bool(vorgabe and vorgabe.rundung_99))
    return None


def mit_mindest(ek, prozent, vorgabe):
    """EK + Aufschlag, mindestens EK + Mindest-Rohertrag (Globale Aufschläge, Wunsch des Nutzers 02.12.2026: bei Kleinteilen bringen
    20 % nur Cent-Beträge – ein Kabel mit 1,04 € EK kostet so 4,04 € statt 1,25 €, mit ,99-Rundung 4,99 €)."""
    vk = ek * (Decimal("100") + prozent) / 100
    mindest = getattr(vorgabe, "mindest_rohertrag", None) or Decimal("0")
    return max(vk, ek + mindest)


def runden(vk, auf_99):
    """Aufschlags-VK: mit „VK auf ,99 aufrunden“ (Globale Aufschläge, Wunsch des Nutzers 02.12.2026) der nächste Preis auf ,99
    nach oben – die Marge rutscht nie unter den Aufschlag –, sonst kaufmännisch auf den Cent. Feste VK werden nie gerundet."""
    if auf_99:
        return (vk - Decimal("0.99")).to_integral_value(rounding=ROUND_CEILING) + Decimal("0.99")
    return vk.quantize(CENT, rounding=ROUND_HALF_UP)


def sonderpreis(artikel, kunde, am=None):
    am = am or date.today()
    for k in Kundenpreis.objects.filter(kunde=kunde, artikel=artikel):
        if (k.gueltig_ab is None or k.gueltig_ab <= am) and (k.gueltig_bis is None or am <= k.gueltig_bis):
            return k.preis
    return None


def verkaufspreis(artikel, kunde=None, am=None):
    """Preisvorschlag für Belege. Gibt (Preis, Quelle) zurück; Quelle: 'sonderpreis', 'stufe' oder None."""
    if kunde is not None:
        preis = sonderpreis(artikel, kunde, am)
        if preis is not None:
            return preis, "sonderpreis"
        stufe = kunde.preisstufe
    else:
        stufe = 1
    preis = stufenpreis(artikel, stufe)
    if preis is None and stufe != 1:  # fehlt die Händlerstufe, gilt ersatzweise VK1
        preis = stufenpreis(artikel, 1)
    return preis, ("stufe" if preis is not None else None)


def preislistenpreis(eintrag, kunde=None):
    """Netto-VK für einen Preislistenartikel: EK des Lieferanten plus globaler Aufschlag der Preisstufe; None ohne Aufschlag."""
    stufe = kunde.preisstufe if kunde is not None else 1
    vorgabe = PreisVorgabe.objects.first()
    prozent = getattr(vorgabe, f"aufschlag_vk{stufe}", None) if vorgabe else None
    if prozent is None and stufe != 1 and vorgabe:
        prozent = vorgabe.aufschlag_vk1
    if prozent is None:
        return None
    return mit_mindest(eintrag.ek, prozent, vorgabe).quantize(CENT, rounding=ROUND_HALF_UP)


def marge(ek, vk):
    """Marge in % vom VK; None, wenn EK oder VK fehlen."""
    if ek is None or not vk:
        return None
    return ((vk - ek) / vk * 100).quantize(CENT, rounding=ROUND_HALF_UP)


def komponenten_zeile(artikel, menge) -> dict:
    """Eine Komponente mit Stück-EK, Stück-VK (VK1) und Marge; EK und VK als Text, damit sie auch in JSON passen."""
    ek, vk = artikel.ek_errechnet, stufenpreis(artikel, 1)
    return {"pk": artikel.pk, "nummer": artikel.nummer, "bezeichnung": artikel.bezeichnung, "typ": artikel.typ, "menge": f"{menge:f}",
            "ek": f"{ek:f}" if ek is not None else "", "vk": f"{vk:f}" if vk is not None else ""}


def gruppen_kalkulation(gruppe) -> dict:
    """Komponenten einer Gruppe mit EK, VK und Marge sowie Summen und Marge des Gruppenpreises."""
    from .models import Systemvorlage
    from .systeme import regel_vk
    zeilen, ek_summe, vk_summe, vollstaendig = [], Decimal("0"), Decimal("0"), True
    teile = list(gruppe.komponenten.select_related("komponente", "preislistenartikel__lieferant", "platz"))
    # Komplettsystem: die Preislistenteile zeigen den VK nach der Regel der Vorlage, damit die Summe dem Systempreis entspricht
    # (eigene Artikel wie Windows mit ihrem VK1, Entscheidung des Nutzers 17.12.2026); sonst VK nach globalem Aufschlag.
    vorlage = Systemvorlage.objects.filter(artikel_id=gruppe.pk).first() if gruppe.pk else None
    ek_teile = sum((k.preislistenartikel.ek * k.menge for k in teile if k.preislistenartikel_id and k.preislistenartikel.ek), Decimal("0"))
    for k in teile:
        if k.preislistenartikel_id:
            p = k.preislistenartikel
            ek = p.ek
            if vorlage is not None:
                vk = regel_vk(vorlage, ek, ek_teile).quantize(CENT, rounding=ROUND_HALF_UP) if ek is not None else None
            else:
                vk = preislistenpreis(p)
            z = {"pk": None, "nummer": p.nummer, "bezeichnung": p.bezeichnung, "typ": "P", "lieferant": p.lieferant.kurz,
                 "bestand": p.bestand, "platz": k.platz.get_art_display() if k.platz_id else ""}
            z.update(ek=ek, vk=vk, menge=k.menge, marge=marge(ek, vk), artikel=None)
        else:
            z = komponenten_zeile(k.komponente, k.menge)
            ek = Decimal(z["ek"]) if z["ek"] else None
            vk = Decimal(z["vk"]) if z["vk"] else None
            z.update(ek=ek, vk=vk, menge=k.menge, marge=marge(ek, vk), artikel=k.komponente, platz=k.platz.get_art_display() if k.platz_id else "")
        if vk is None or (ek is None and z["typ"] != "L"):  # Leistungen ohne Kosten sind keine Lücke
            vollstaendig = False
        ek_summe += (ek or Decimal("0")) * k.menge
        vk_summe += (vk or Decimal("0")) * k.menge
        zeilen.append(z)
    preis = stufenpreis(gruppe, 1)
    return {"system": vorlage is not None or any(z["typ"] == "P" for z in zeilen), "zeilen": zeilen, "ek": ek_summe, "vk": vk_summe, "marge": marge(ek_summe, vk_summe) if zeilen else None, "vollstaendig": vollstaendig,
            "preis": preis, "preis_marge": marge(ek_summe, preis) if zeilen else None}
