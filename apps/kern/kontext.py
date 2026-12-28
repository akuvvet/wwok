"""Gemeinsame Template-Variablen und der aktive Mandant der Anfrage."""
from .models import Mandant

# Bereiche ohne eigenes Hauptmenü gehören zu einem anderen: Shop zu Verkauf, ESD-Keys zu Artikel
BEREICH = {"shop": "verkauf", "esd": "lager"}
MANDANT_COOKIE = "wwok_mandant"  # letzter Mandant je Browser, gilt auch nach neuer Anmeldung


def mandant_oder_none(request):
    """Mandant der Sitzung; sonst der zuletzt in diesem Browser gewählte; sonst der einzige aktive."""
    aktive = Mandant.objects.filter(aktiv=True)
    mandant_id = request.session.get("mandant_id")
    if mandant_id:
        mandant = aktive.filter(pk=mandant_id).first()
        if mandant:
            return mandant
    cookie = request.COOKIES.get(MANDANT_COOKIE, "")
    mandant = aktive.filter(pk=cookie).first() if cookie.isdigit() else None
    if mandant is None and aktive.count() == 1:
        mandant = aktive[0]
    if mandant is not None:
        request.session["mandant_id"] = mandant.pk
    return mandant


def hauptbereich(request):
    treffer = getattr(request, "resolver_match", None)
    namensraum = treffer.namespace if treffer else ""
    if treffer and not namensraum and treffer.url_name == "dashboard":
        namensraum = "dashboard"  # Startseite ohne Namensraum
    return {"hauptbereich": BEREICH.get(namensraum, namensraum)}


# Pfad im Kopfbereich: Bereich › Menüpunkt (wie in der Seitenleiste). Je Namensraum der Bereich und die Menüpunkte mit den
# URL-Namen, die zu ihnen gehören („name*“ = Präfix, „*“ = alle übrigen). Reihenfolge zählt: der erste Treffer gewinnt.
PFAD = {
    "verkauf": ("Verkauf", [("Alle Belege", "verkauf:belege", ["belege"]),
                            ("Wiederkehrende Bestellungen", "verkauf:abos", ["abo*"]),
                            ("Versandliste", "verkauf:versandliste", ["versandliste", "versand_*", "packen"]),
                            ("Angebote nachfassen", "verkauf:nachfassen", ["nachfassen*", "nicht_nachfassen"]),
                            ("Kunde", "verkauf:start", ["*"])]),
    "shop": ("Verkauf", [("Shop & Online", "shop:uebersicht", ["*"])]),
    "einkauf": ("Einkauf", [("Lieferant", "einkauf:lieferanten", ["lieferant*", "ruecksendung*"]),
                            ("Bestellvorschlag", "einkauf:vorschlag", ["vorschlag"]),
                            ("Bestellungen", "einkauf:bestellungen", ["bestell*", "aus_beleg", "abweichungen"]),
                            ("Wareneingänge", "einkauf:wareneingaenge", ["wareneingang*"]),
                            ("Lieferantenrechnungen", "einkauf:rechnungen", ["rechnung*", "sepa"]),
                            ("Lieferanten-Gutschriften", "einkauf:gutschriften", ["gutschrift*"]),
                            ("Preislistenartikel", "einkauf:preislistenartikel", ["preislistenartikel"]),
                            ("Lieferantenvergleich", "einkauf:preisvergleich", ["preisvergleich*"]),
                            ("Günstigster EK", "einkauf:bestpreise", ["bestpreise"]),
                            ("RMA", "einkauf:rma_liste", ["rma*"]),
                            ("Preislisten & EK-Import", "einkauf:preislisten", ["preisliste*", "artikelpreise", "preispruefliste"])]),
    "lager": ("Artikel", [("Inventur / Zählliste", "lager:inventur_liste", ["inventur_liste"]),
                          ("Seriennummern", "lager:seriennummern", ["seriennummer*", "position_sn"]),
                          ("Artikel & Bestand", "lager:uebersicht", ["*"])]),
    "esd": ("Artikel", [("ESD-Keys", "esd:uebersicht", ["*"])]),
    "werkstatt": ("Werkstatt", [("Annahme", "werkstatt:annahme", ["annahme"]),
                                ("Reparaturen", "werkstatt:liste", ["*"])]),
    "finanzen": ("Finanzen", [("Mahnwesen", "finanzen:mahnwesen", ["mahn*"]),
                              ("Zahlungen Kunden", "finanzen:bank", ["bank*", "lastschrift*"]),
                              ("Zahlungen Lieferanten", "finanzen:zahlungen_lieferanten", ["zahlungen_lieferanten"]),
                              ("Offene Posten Lieferanten", "finanzen:op_lieferanten", ["op_lieferanten"]),
                              ("Kassenbuch", "finanzen:kassenbuch", ["kassenbuch"]),
                              ("DATEV-Export", "finanzen:datev", ["datev"]),
                              ("Offene Posten Kunden", "finanzen:offene_posten", ["*"])]),
}


def _passt(name: str, muster: list) -> bool:
    return any(m == "*" or m == name or (m.endswith("*") and name.startswith(m[:-1])) for m in muster)


def seitenpfad(request):
    """Pfad für den Kopfbereich: [(Text, URL oder None), …]. Die aktuelle Seite hängt die Vorlage aus dem Seitentitel an."""
    from django.urls import NoReverseMatch, reverse
    treffer = getattr(request, "resolver_match", None)
    benutzer = getattr(request, "user", None)
    if treffer is None or benutzer is None or not benutzer.is_authenticated:
        return {}
    if not treffer.namespace and treffer.url_name == "dashboard":
        return {"seitenpfad": [("Dashboard", None)]}
    if not treffer.namespace and treffer.url_name == "heute":
        return {"seitenpfad": [("Heute dran", None)]}
    if not treffer.namespace and treffer.url_name == "auswertungen":
        return {"seitenpfad": [("Auswertungen", None)]}
    if not treffer.namespace and treffer.url_name == "kennzahlen":
        return {"seitenpfad": [("Kennzahlen", None)]}
    eintrag = PFAD.get(treffer.namespace)
    if eintrag is None:
        return {}
    bereich, punkte = eintrag
    for text, ziel, muster in punkte:
        if _passt(treffer.url_name or "", muster):
            try:
                url = reverse(ziel)
            except NoReverseMatch:
                url = None
            return {"seitenpfad": [(bereich, None), (text, None if url == request.path else url)]}
    return {"seitenpfad": [(bereich, None)]}


def version(request):
    """Programmversion für die Fußzeile – bei Rückfragen sieht man sofort, welcher Stand läuft."""
    from config import __version__
    return {"wwok_version": __version__}


def aktiver_mandant(request):
    """Für die Kopfzeile: unter welcher Firma gerade gearbeitet wird."""
    benutzer = getattr(request, "user", None)
    if benutzer is None or not benutzer.is_authenticated:
        return {}
    return {"aktiver_mandant": getattr(request, "mandant", None) or mandant_oder_none(request),
            "alle_mandanten": Mandant.objects.filter(aktiv=True)}


def ohne_lieferant_hinweis(request):
    """Info-Symbol in der Kopfzeile (Wunsch des Nutzers 06.12.2026): von wwok wegen „kein Lieferant“ offline genommene Artikel der
    letzten 7 Tage und Gruppenartikel, deren Komponente noch zu tauschen ist. Zwei einfache Zählungen; nur für angemeldete Benutzer."""
    benutzer = getattr(request, "user", None)
    if benutzer is None or not benutzer.is_authenticated:
        return {}
    from datetime import timedelta

    from django.db.models import Q
    from django.utils import timezone

    from apps.stammdaten.models import Artikel
    seit = timezone.now() - timedelta(days=7)
    from apps.einkauf.ohne_quelle import meldenswert
    qs = meldenswert(Artikel.objects.filter(ohne_lieferant_offline_am__isnull=False, online=False)).filter(
        Q(ohne_lieferant_offline_am__gte=seit) | Q(typ="G"))
    anzahl = qs.count()
    if not anzahl:
        return {}
    # beim Aufklappen: die neuesten mit Grund (Wunsch des Nutzers 06.12.2026), Gruppenartikel zuerst – dort ist etwas zu tun
    liste = list(qs.order_by("-typ", "-ohne_lieferant_offline_am").only("pk", "nummer", "bezeichnung", "typ", "ohne_lieferant_grund")[:8])
    return {"ohne_lieferant_hinweis": anzahl, "ohne_lieferant_liste": liste}


VK_UNTER_EK_CACHE = "wwok_vk_unter_ek"


def vk_unter_ek_liste():
    """Aktive Lagerartikel, deren fester VK unter dem gültigen EK liegt (Wunsch des Nutzers 10.12.2026): [(Artikel, Text)]."""
    from django.db.models import Q

    from apps.stammdaten.models import Artikel, ek_je_artikel, vk_unter_ek, vk_unter_ek_text
    kandidaten = list(Artikel.objects.filter(typ="A", nicht_aktiv=False).filter(
        Q(vk1__isnull=False) | Q(vk2__isnull=False) | Q(vk3__isnull=False)).order_by("nummer"))
    eks = ek_je_artikel(kandidaten)
    liste = []
    for a in kandidaten:
        ek = eks[a.pk][0]
        stufen = vk_unter_ek(a, ek)
        if stufen:
            liste.append((a, vk_unter_ek_text(a, ek, stufen)))
    return liste


def vk_unter_ek_hinweis(request):
    """Glocke in der Kopfzeile: Artikel mit festem VK unter dem EK. Für 5 Minuten zwischengespeichert, damit nicht jede Seite
    alle festen Preise durchrechnet."""
    benutzer = getattr(request, "user", None)
    if benutzer is None or not benutzer.is_authenticated:
        return {}
    from django.core.cache import cache
    daten = cache.get(VK_UNTER_EK_CACHE)
    if daten is None:
        daten = [(a.pk, a.nummer, a.bezeichnung, text) for a, text in vk_unter_ek_liste()]
        cache.set(VK_UNTER_EK_CACHE, daten, 300)
    if not daten:
        return {}
    return {"vk_unter_ek_hinweis": len(daten), "vk_unter_ek_liste": daten[:8]}
