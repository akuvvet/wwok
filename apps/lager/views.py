from collections import Counter
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.db import transaction
from django.db.models import Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.einkauf.ohne_quelle import meldenswert
from apps.kern.models import Mandant
from apps.kern.rechte import ist_admin
from apps.kern.seiten import blaettern
from apps.shop.models import Shop, ShopArtikel
from apps.stammdaten.models import (KENNUNGEN, Artikel, ArtikelMandant, Kategorie, _ek_quelle, ek_je_artikel, ek_ohne_import, ek_stand, keine_leistung, guenstigster_ek_hinweis, sonder_ek_hinweis, vk_unter_ek, vk_unter_ek_text,
                                    preisliste_stand,
                                    kennungen_filter)
from apps.stammdaten.preise import gruppen_kalkulation
from apps.verkauf.views import mit_mandant

from apps.verkauf.models import Beleg, Position

from .models import (Bewegungsart, Lagerbewegung, Reparaturbewegung, Seriennummer, Zaehlung, bestand, reparaturbestand, reserviert,
                     reserviert_je_artikel)
from .services import (artikel_zum_code, buche_manuell, inventur, inventur_abschliessen, preisaenderung_ausfuehren,
                       preisaenderung_planen, preisaenderung_recht, preisaenderung_stand, reparatur_ausbuchen, reparatur_umbuchen,
                       retoure_aus_gutschrift, seriennummer_wieder_einlagern, seriennummern_einlagern, seriennummern_zuordnen,
                       umbuchen, zaehlung_addieren, zaehlung_korrigieren, zeilen)

MANUELL = [Bewegungsart.WARENEINGANG, Bewegungsart.EIGENVERBRAUCH, Bewegungsart.RETOURE, Bewegungsart.KORREKTUR]


def zahl(text, standard=None):
    text = (text or "").strip().replace(",", ".")
    if not text:
        return standard
    try:
        wert = Decimal(text)
    except InvalidOperation:
        raise ValueError(f"Ungültige Zahl: {text}")
    if not wert.is_finite():
        raise ValueError(f"Ungültige Zahl: {text}")
    return wert


def suche(q, artikel=None, mandant=None):
    """Artikelsuche der Listen (Artikel & Bestand, Inventur): dieselbe Syntax wie in der Belegmaske (apps/stammdaten/suche.py):
    Wörter in beliebiger Reihenfolge in Nummer, Bezeichnung, Herstellernummer, Hersteller oder einer Kennung (EAN, ASIN, SKU,
    FNSKU, ISBN, UPC, eBay-ID), „*“ = alle, „%“ wie LIKE, „>5“ = Lagerbestand des Mandanten über 5."""
    from apps.stammdaten.suche import artikel_filtern
    artikel = Artikel.objects.filter(nicht_aktiv=False) if artikel is None else artikel
    return artikel_filtern(artikel, q, mandant)




def kategorien_baum():
    """Alle Kategorien als flache Liste (Hauptkategorie, darunter eingerückt die Unterkategorien) für das Filter-Auswahlfeld."""
    alle = list(Kategorie.objects.order_by("name"))
    kinder = {}
    for k in alle:
        kinder.setdefault(k.eltern_id, []).append(k)
    ergebnis, gesehen, pfade = [], set(), {}

    def anhaengen(eltern_id, tiefe):
        for k in kinder.get(eltern_id, []):
            if k.pk in gesehen:  # Schutz gegen Zyklen
                continue
            gesehen.add(k.pk)
            k.einrueckung = "  " * (tiefe - 1) + "– " if tiefe else ""
            # Pfad wie str(k), ohne Abfrage je Ebene: steht mit Nummer im Suchfeld des Filters (Wunsch des Nutzers 07.12.2026)
            k.pfad = f"{pfade[eltern_id]} › {k.name}" if eltern_id in pfade else k.name
            pfade[k.pk] = k.pfad
            ergebnis.append(k)
            anhaengen(k.pk, tiefe + 1)

    anhaengen(None, 0)
    return ergebnis


OHNE_KATEGORIE = "ohne"


def nach_kategorie(artikel, kategorie):
    """Gewählte Kategorie samt Unterkategorien (bis zu drei Ebenen); leer oder ungültig = kein Filter.
    „ohne“ = Artikel ohne Hauptkategorie (Wunsch des Nutzers 10.12.2026: zum Aufräumen)."""
    if kategorie == OHNE_KATEGORIE:
        return artikel.filter(kategorie__isnull=True)
    if not kategorie.isdigit():
        return artikel
    ids = {int(kategorie)}
    for _ in range(3):
        ids |= set(Kategorie.objects.filter(eltern_id__in=ids).values_list("pk", flat=True))
    # Haupt- oder weitere Kategorie; distinct, weil ein Artikel über mehrere Kategorien des Baums zweimal vorkommen kann
    return artikel.filter(Q(kategorie_id__in=ids) | Q(weitere_kategorien__in=ids)).distinct()


def dubletten_anzahl() -> int:
    from apps.stammdaten.dubletten import anzahl
    return anzahl()


@mit_mandant
def uebersicht(request):
    q = request.GET.get("q", "").strip()
    nur_bestand = request.GET.get("bestand") == "1"
    nicht_aktiv = request.GET.get("nicht_aktiv") == "1"  # Haken: nur die als nicht aktiv markierten Artikel
    kategorie = request.GET.get("kategorie", "")
    summen = {s["artikel"]: s["s"] for s in Lagerbewegung.objects.filter(mandant=request.mandant)
              .values("artikel").annotate(s=Sum("menge"))}
    reparatur = {s["artikel"]: s["s"] for s in Reparaturbewegung.objects.filter(mandant=request.mandant)
                 .values("artikel").annotate(s=Sum("menge"))}
    # Leistungen (Typ L) haben keinen Bestand und gehören nicht in diese Liste (Wunsch des Nutzers 04.12.2026); gepflegt
    # werden sie in der Verwaltung unter „Leistungsartikel“
    basis = Artikel.objects.filter(nicht_aktiv=nicht_aktiv).exclude(typ="L")
    artikel = nach_kategorie(suche(q, basis, request.mandant) if q else basis, kategorie)
    if nur_bestand:
        artikel = artikel.filter(pk__in=[a for a, s in (*summen.items(), *reparatur.items()) if s])
    vk_unter = request.GET.get("vk_unter_ek") == "1"  # aus der Glocke: fester VK unter dem EK
    if vk_unter:
        from apps.kern.kontext import vk_unter_ek_liste
        artikel = artikel.filter(pk__in=[a.pk for a, _ in vk_unter_ek_liste()])
    ausgabe = request.GET.get("ausgabe", "")
    if ausgabe in ("csv", "xlsx"):  # Exportieren: die ganze gefilterte Liste (Wunsch des Nutzers 02.12.2026)
        return _artikel_export(request, ausgabe, artikel, summen)
    from urllib.parse import urlencode
    export_parameter = urlencode({k: request.GET[k] for k in ("q", "kategorie", "bestand", "nicht_aktiv", "vk_unter_ek") if request.GET.get(k)})
    # Sortierbare Spalten (Wunsch des Nutzers 03.12.2026): erster Klick aufsteigend, zweiter absteigend. Nummer und Bezeichnung
    # sortiert die Datenbank; die errechneten Spalten (VK, Bestände, EK, Update) werden für die ganze gefilterte Liste errechnet.
    sort = request.GET.get("sort", "")
    schluessel = sort.lstrip("-")
    if schluessel not in LISTE_SORTIERUNG:
        sort = schluessel = ""
    absteigend = sort.startswith("-")
    artikel = artikel.select_related("steuersatz", "kategorie__eltern__eltern")
    if ausgabe in ANSICHT_AUSGABEN:  # die Tabelle, wie sie zu sehen ist: alle gefilterten Zeilen (Wunsch des Nutzers 04.12.2026)
        if schluessel in ("", "nummer", "bezeichnung"):
            alle = _uebersicht_zeilen(request.mandant, list(artikel.order_by(("-" if absteigend else "") + (schluessel or "nummer"), "nummer")),
                                      summen, reparatur)
        else:
            alle = _sortieren(_uebersicht_zeilen(request.mandant, list(artikel.order_by("nummer")), summen, reparatur), schluessel, absteigend)
        return _ansicht_export(request, ausgabe, alle)
    if schluessel in ("", "nummer", "bezeichnung"):
        feld = schluessel or "nummer"
        seite, parameter = blaettern(request, artikel.prefetch_related("bilder").order_by(("-" if absteigend else "") + feld, "nummer"))
        zeilen = _uebersicht_zeilen(request.mandant, list(seite.object_list), summen, reparatur)
    else:
        zeilen = _sortieren(_uebersicht_zeilen(request.mandant, list(artikel.order_by("nummer")), summen, reparatur), schluessel, absteigend)
        seite, parameter = blaettern(request, zeilen)
        zeilen = list(seite.object_list)
        from django.db.models import prefetch_related_objects
        prefetch_related_objects([z["artikel"] for z in zeilen], "bilder")
    basis = request.GET.copy()
    basis.pop("seite", None)
    basis.pop("sort", None)
    basis = basis.urlencode()
    kopf = {name: {"url": (f"?{basis}&" if basis else "?") + "sort=" + ("-" + name if sort == name else name),
                   "pfeil": ("▼" if absteigend else "▲") if schluessel == name or (not schluessel and name == "nummer") else ""}
            for name in LISTE_SORTIERUNG}
    lagerwert = Decimal("0")  # mit demselben EK wie der VK: Import-EK, sonst manueller EK (README 18)
    mit_bestand = list(Artikel.objects.filter(pk__in=[k for k, s in summen.items() if s]))
    for pk, (ek, _) in ek_je_artikel(mit_bestand).items():
        if ek is not None:
            lagerwert += summen[pk] * ek
    return render(request, "lager/uebersicht.html", {
        "zeilen": zeilen, "q": q, "nur_bestand": nur_bestand, "export_parameter": export_parameter,
        "ansicht_parameter": export_parameter + (("&" if export_parameter else "") + "sort=" + sort if sort else ""), "nicht_aktiv": nicht_aktiv, "vk_unter": vk_unter, "lagerwert": lagerwert.quantize(Decimal("0.01")),
        "seite": seite, "parameter": parameter, "kategorie": kategorie, "kategorien": kategorien_baum(), "sort": sort, "kopf": kopf,
        "dubletten": dubletten_anzahl(),
        "ohne_lieferant": meldenswert(Artikel.objects.filter(ohne_lieferant_offline_am__isnull=False, online=False)).count()})


SAMMEL_MAX = 500  # mehr als eine Seite ist nie markiert; Schutz gegen übergroße Anfragen


PREIS_VORSCHAU_ZEILEN = 30


def _preis_eingaben(request):
    """(Prozent, Stufen, Stufenwahl) aus dem Formular der Sammeländerung."""
    prozent = zahl(request.POST.get("prozent", "").replace("%", "").replace(" ", ""))
    if prozent is None:
        raise ValueError("Bitte die Preisänderung in Prozent eingeben, z. B. 5 oder -5.")
    wahl = request.POST.get("stufe", "")
    return prozent, ((int(wahl),) if wahl in ("1", "2", "3") else (1, 2, 3)), wahl


def _preis_aktion(request, aktion, artikel, ziel):
    """VK der markierten Artikel in Prozent ändern: erst Vorschau („preis“), dann ausführen („preis_ausfuehren“)."""
    try:
        prozent, stufen, wahl = _preis_eingaben(request)
        if aktion == "preis_ausfuehren":
            anzahl = preisaenderung_ausfuehren([a.pk for a in artikel], prozent, stufen, request.POST.get("stand", ""),
                                               ist_admin(request.user))
            messages.success(request, f"VK bei {anzahl} Artikel(n) geändert.")
            return redirect(ziel)
        plan = preisaenderung_planen(artikel, prozent, stufen)
        preisaenderung_recht(plan, ist_admin(request.user))
    except ValueError as fehler:
        messages.error(request, str(fehler))
        return redirect(ziel)
    u = plan["uebersprungen"]
    gruende = [(u["fix"], "„VK fest“ (Preis-Radar, bleibt unverändert)"),
               (u["aufschlag"], "ohne festen VK in der gewählten Stufe (folgt EK + Aufschlag)"),
               (u["system"], "Komplettsystem (Preis kommt aus der Systemvorlage)")]
    zeilen_ = sorted(plan["zeilen"], key=lambda z: not z["warnungen"])  # Warnungen zuerst, damit man sie sieht
    return render(request, "lager/preis_vorschau.html", {
        "zeilen": zeilen_[:PREIS_VORSCHAU_ZEILEN], "weitere": max(len(zeilen_) - PREIS_VORSCHAU_ZEILEN, 0),
        "preise": len(zeilen_), "anzahl": len({z["artikel"].pk for z in zeilen_}),
        "warnungen": sum(1 for z in zeilen_ if z["warnungen"]), "gruende": [(len(liste), text) for liste, text in gruende if liste],
        "artikel": artikel, "prozent": prozent, "prozent_text": f"{prozent:+f}".replace(".", ","), "stufe": wahl,
        "stand": preisaenderung_stand(plan), "zurueck": request.POST.get("zurueck", ""), "ziel": ziel})


@mit_mandant
@require_POST
def sammelaktion(request):
    """Markierte Artikel aus Artikel & Bestand auf einmal einer Kategorie zuordnen, (nicht) aktiv oder on-/offline setzen, den
    Lagerplatz setzen oder den VK in Prozent ändern (Wünsche des Nutzers 10.12. und 24.12.2026). Jeder Artikel wird einzeln
    gespeichert, damit Änderungsprotokoll und Historie stimmen.
    Löschen gibt es hier bewusst nicht: Artikel aus Belegen müssen erhalten bleiben."""
    from django.urls import reverse
    zurueck = request.POST.get("zurueck", "")
    ziel = reverse("lager:uebersicht") + ("?" + zurueck if zurueck and not zurueck.startswith(("/", "http")) else "")
    ids = list(dict.fromkeys(int(x) for x in request.POST.getlist("artikel") if x.isdigit()))[:SAMMEL_MAX]
    artikel = list(Artikel.objects.filter(pk__in=ids).exclude(typ="L").order_by("nummer"))
    if not artikel:
        messages.error(request, "Bitte zuerst Artikel ankreuzen.")
        return redirect(ziel)
    aktion = request.POST.get("aktion")
    if aktion == "kategorie":
        wahl = request.POST.get("ziel_kategorie", "")
        kategorie = Kategorie.objects.filter(pk=wahl).first() if wahl.isdigit() else None
        if kategorie is None:
            messages.error(request, "Bitte eine Kategorie wählen.")
            return redirect(ziel)
        geaendert = [a for a in artikel if a.kategorie_id != kategorie.pk]
        with transaction.atomic():
            for a in geaendert:
                a.kategorie = kategorie
                a.save()
        messages.success(request, f"{len(geaendert)} Artikel der Kategorie {kategorie} zugeordnet"
                         + (f" ({len(artikel) - len(geaendert)} waren schon dort)." if len(geaendert) < len(artikel) else "."))
    elif aktion in ("nicht_aktiv", "aktiv"):
        wert = aktion == "nicht_aktiv"
        geaendert = [a for a in artikel if a.nicht_aktiv != wert]
        with transaction.atomic():
            for a in geaendert:
                a.nicht_aktiv = wert
                a.save()
        messages.success(request, f"{len(geaendert)} Artikel " + ("auf „nicht aktiv“ gesetzt." if wert else "wieder aktiv gesetzt."))
    elif aktion in ("online", "offline"):  # gilt am Artikel, also für beide Mandanten
        wert = aktion == "online"
        geaendert = [a for a in artikel if a.online != wert]
        with transaction.atomic():
            for a in geaendert:
                a.online = wert
                a.save()
        messages.success(request, f"{len(geaendert)} Artikel " + ("online gestellt." if wert else "offline gestellt."))
    elif aktion == "lagerplatz":  # je Mandant
        platz = request.POST.get("lagerplatz", "").strip()[:40]
        if not platz:
            messages.error(request, "Bitte einen Lagerplatz eingeben.")
            return redirect(ziel)
        anzahl = 0
        with transaction.atomic():
            for a in artikel:
                daten, _ = ArtikelMandant.objects.get_or_create(artikel=a, mandant=request.mandant)
                if daten.lagerplatz != platz:
                    daten.lagerplatz = platz
                    daten.save()
                    anzahl += 1
        messages.success(request, f"Lagerplatz „{platz}“ bei {anzahl} Artikel(n) gesetzt ({request.mandant.kurzname}).")
    elif aktion in ("preis", "preis_ausfuehren"):
        return _preis_aktion(request, aktion, artikel, ziel)
    else:
        messages.error(request, "Unbekannte Aktion.")
    return redirect(ziel)


ONLINE_REIHENFOLGE = {"nein": 0, "verdeckt": 1, "ja": 2}
LISTE_SORTIERUNG = {
    "nummer": lambda z: z["artikel"].nummer, "bezeichnung": lambda z: z["artikel"].bezeichnung.lower(),
    "herst": lambda z: (z["artikel"].herstellernummer or "").strip().lower() or None,
    "kategorie": lambda z: z["kategorie"].lower() or None,
    "online": lambda z: ONLINE_REIHENFOLGE[z["online"][0]], "vk": lambda z: z["vk"], "lager": lambda z: z["bestand"],
    "res": lambda z: z["reserviert"], "frei": lambda z: z["verfuegbar"], "rep": lambda z: z["reparatur"], "ek": lambda z: z["ek"],
    "update": lambda z: z["update"],
}


def _uebersicht_zeilen(mandant, artikel_liste, summen, reparatur):
    """Zeilen der Lagerübersicht mit wenigen Abfragen für die ganze Liste (nicht je Zeile)."""
    zeilen = []
    eks = ek_je_artikel(artikel_liste)
    stand = preisliste_stand(a.pk for a in artikel_liste)  # Schlüssel = Artikel mit Preislisten-EK
    reserviert_summen = reserviert_je_artikel(mandant, [a.pk for a in artikel_liste if summen.get(a.pk)])
    from apps.stammdaten.models import PreisVorgabe
    from apps.stammdaten.preise import LADEN as LADEN_EK, stufenpreis
    stufe = mandant.standard_vk  # Standard-VK des Mandanten (Verwaltung → Mandanten)
    vorgabe = PreisVorgabe.objects.first()
    # dieselbe Regel wie Artikel.objects.shop_sichtbar(): verdeckt nur, wenn alle Kategorien (Haupt- und weitere) offline sind
    wegen_kategorie = set(Artikel.objects.wegen_kategorie_offline().filter(pk__in=[a.pk for a in artikel_liste]).values_list("pk", flat=True))
    shops = list(Shop.objects.filter(mandant=mandant, aktiv=True).values_list("pk", flat=True))
    # Kategorie-Spalte (Wunsch des Nutzers 10.12.2026): Name der Kategorie, Pfad beim Überfahren – eine Abfrage für alle
    kategorien = {k.pk: k for k in kategorien_baum()} if any(a.kategorie_id for a in artikel_liste) else {}
    im_shop = Counter(ShopArtikel.objects.filter(shop_id__in=shops, im_shop_aktiv=True, artikel__in=[a.pk for a in artikel_liste])
                      .values_list("artikel_id", flat=True))  # in wie vielen Shops des Mandanten schon gemeldet
    for a in artikel_liste:
        b = summen.get(a.pk, Decimal("0"))
        r = reserviert_summen.get(a.pk, Decimal("0")) if b else Decimal("0")
        ek, quelle = eks[a.pk]
        if not a.online:
            online = ("nein", "nicht online")
        elif a.nicht_aktiv:
            online = ("verdeckt", "online gesetzt, aber nicht im Shop: Artikel ist nicht aktiv")
        elif a.pk in wegen_kategorie:
            online = ("verdeckt", "online gesetzt, aber nicht im Shop: Kategorie ist offline")
        elif a.typ in ("A", "G") and im_shop[a.pk] < len(shops):  # nur diese Typen gehen an den Shop
            online = ("verdeckt", "online gesetzt, aber noch nicht im Shop sichtbar: noch nicht mit dem Shop abgeglichen")
        else:
            online = ("ja", "online – im Shop sichtbar")
        k = kategorien.get(a.kategorie_id)
        zeilen.append({"artikel": a, "kategorie": k.name if k else "", "kategorie_pfad": k.pfad if k else "", "online": online, "vk": stufenpreis(a, stufe, vorgabe, ek if a.typ == "A" else LADEN_EK), "bestand": b, "reserviert": r, "verfuegbar": max(b - r, Decimal("0")), "reparatur": reparatur.get(a.pk, Decimal("0")),
                       "ek": ek, "ek_quelle": quelle, "ek_rot": ek_ohne_import(a, quelle, a.pk in stand), "update": ek_stand(a, stand),
                       "vk_rot": vk_unter_ek_text(a, ek, vk_unter_ek(a, ek))})
    return zeilen


def _sortieren(zeilen, schluessel, absteigend):
    """Nach einer errechneten Spalte sortieren; Zeilen ohne Wert stehen immer am Ende."""
    leer = [z for z in zeilen if LISTE_SORTIERUNG[schluessel](z) is None]
    return sorted((z for z in zeilen if LISTE_SORTIERUNG[schluessel](z) is not None), key=LISTE_SORTIERUNG[schluessel],
                  reverse=absteigend) + leer


ANSICHT_AUSGABEN = ("ansicht_xlsx", "ansicht_csv", "ansicht_text")


def _ansicht_export(request, ausgabe, zeilen):
    from django.http import HttpResponse

    from .ansicht_export import csv_ansicht, text_ansicht, xlsx_ansicht
    stufe = request.mandant.standard_vk
    if ausgabe == "ansicht_text":  # „Tabelle kopieren“ holt den Text und legt ihn in die Zwischenablage
        antwort = HttpResponse(text_ansicht(zeilen, stufe), content_type="text/plain; charset=utf-8")
        antwort["Cache-Control"] = "no-store"
        return antwort
    name = f"artikel-bestand-{request.mandant.kurzname}-{timezone.localdate():%Y-%m-%d}".lower()
    if ausgabe == "ansicht_csv":
        antwort = HttpResponse(csv_ansicht(zeilen, stufe), content_type="text/csv; charset=utf-8")
        endung = "csv"
    else:
        antwort = HttpResponse(xlsx_ansicht(zeilen, stufe), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        endung = "xlsx"
    antwort["Content-Disposition"] = f'attachment; filename="{name}.{endung}"'
    return antwort


def _artikel_export(request, ausgabe, artikel, summen):
    from django.http import HttpResponse

    from .artikel_export import csv_export, xlsx_export, zeilen
    daten = zeilen(artikel, summen)
    name = f"artikel-{request.mandant.kurzname}-{timezone.localdate():%Y-%m-%d}".lower()
    if ausgabe == "csv":
        antwort = HttpResponse(csv_export(daten), content_type="text/csv; charset=utf-8")
    else:
        antwort = HttpResponse(xlsx_export(daten), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    antwort["Content-Disposition"] = f'attachment; filename="{name}.{ausgabe}"'
    return antwort


@mit_mandant
def artikel_detail(request, artikel_id):
    artikel = get_object_or_404(Artikel, pk=artikel_id)
    daten = ArtikelMandant.objects.filter(artikel=artikel, mandant=request.mandant).first()
    b = bestand(request.mandant, artikel)
    r = reserviert(request.mandant, artikel)
    gruppe = None
    if artikel.typ == "G":  # Bestand einer Gruppe ergibt sich aus den Komponenten
        from .models import gruppen_verfuegbar
        gruppe = gruppen_verfuegbar(request.mandant, artikel)
        if artikel.komponenten.filter(preislistenartikel__isnull=False).exists() and gruppe is not None:
            b = gruppe  # PC-System: Bestand = kleinster Bestand der Lieferantenartikel (Wunsch des Nutzers 17.12.2026)
    from apps.einkauf.models import WareneingangPosition
    from apps.einkauf.services import offen_bestellt
    letzter_we = WareneingangPosition.objects.filter(
        artikel=artikel, wareneingang__mandant=request.mandant, wareneingang__gebucht=True
    ).select_related("wareneingang__lieferant").order_by("-wareneingang__datum", "-id").first()
    ek, ek_quelle = _ek_quelle(artikel)
    from apps.stammdaten import historie as artikel_historie
    from apps.stammdaten.preise import stufenpreis
    eingabe_am, eingabe_von = artikel_historie.eingabe(artikel)
    vk1 = stufenpreis(artikel, 1)  # wirksamer VK1 netto (fest oder aus EK + Aufschlag), je Preiseinheit
    stueck = vk1 / Decimal(artikel.preiseinheit or 1) if vk1 is not None else None  # Grundpreis wie im Beleg aus dem Stückpreis
    brutto = stueck * (1 + artikel.steuersatz.prozent / 100) if stueck is not None else None
    return render(request, "lager/artikel.html", {
        "eingabe_am": eingabe_am, "eingabe_von": eingabe_von, "historie": artikel_historie.historie(artikel, request.mandant),
        "historie_max": artikel_historie.HISTORIE_MAX, "weitere_kategorien": artikel.weitere_kategorien.order_by("name"),
        "grundpreis_netto": artikel.grundpreis_text(stueck), "grundpreis_brutto": artikel.grundpreis_text(brutto),
        "ek": ek, "ek_quelle": ek_quelle, "ek_datum": artikel.ek_datum(ek_quelle), "ek_rot": ek_ohne_import(artikel, ek_quelle),
        "sonder_ek": sonder_ek_hinweis(artikel), "ek_herkunft_text": guenstigster_ek_hinweis(artikel), "vk_rot": vk_unter_ek_text(artikel, ek, vk_unter_ek(artikel, ek)),
        "bestellt": offen_bestellt(request.mandant, artikel), "letzter_we": letzter_we,
        "lieferanten": artikel.lieferanten.select_related("lieferant").order_by("ek"),
        "gruppe_verfuegbar": gruppe, "kalkulation": gruppen_kalkulation(artikel) if artikel.typ == "G" else None,
        "artikel": artikel, "daten": daten, "bestand": b, "reserviert": r, "verfuegbar": max(b - r, Decimal("0")),
        "bewegungen": Lagerbewegung.objects.filter(mandant=request.mandant, artikel=artikel).select_related("beleg", "benutzer")[:100],
        "reparatur": reparaturbestand(request.mandant, artikel),
        "reparaturbewegungen": Reparaturbewegung.objects.filter(mandant=request.mandant, artikel=artikel).select_related("beleg", "benutzer")[:100],
        "arten": [(a.value, a.label) for a in MANUELL],
        "seriennummern": Seriennummer.objects.filter(mandant=request.mandant, artikel=artikel).select_related(
            "position__beleg", "wareneingang__lieferant")[:200],
        # Rückverfolgung ohne Seriennummer: von welchem Lieferanten kam der Artikel zuletzt
        "wareneingaenge": WareneingangPosition.objects.filter(
            artikel=artikel, wareneingang__mandant=request.mandant, wareneingang__gebucht=True
        ).select_related("wareneingang__lieferant").order_by("-wareneingang__datum", "-id")[:20],
        "andere_mandanten": Mandant.objects.filter(aktiv=True).exclude(pk=request.mandant.pk)})


@mit_mandant
@require_POST
def buchen(request, artikel_id):
    artikel = get_object_or_404(Artikel, pk=artikel_id)
    try:
        keine_leistung(artikel)
        menge = zahl(request.POST.get("menge"))
        if menge is None:
            raise ValueError("Menge fehlt.")
        art = request.POST.get("art")
        if art not in [a.value for a in MANUELL]:
            raise ValueError("Diese Buchungsart ist hier nicht erlaubt.")
        seriennummern = zeilen(request.POST.get("seriennummern"))
        if seriennummern and art not in (Bewegungsart.WARENEINGANG, Bewegungsart.RETOURE):
            raise ValueError("Seriennummern nur bei Wareneingang oder Retoure.")
        if seriennummern and len(seriennummern) != abs(menge):
            raise ValueError(f"{len(seriennummern)} Seriennummern, aber Menge {abs(menge):f}.")
        with transaction.atomic():  # schlägt die Seriennummer fehl, wird auch die Bestandsbuchung zurückgenommen
            ek = zahl(request.POST.get("ek"))
            buche_manuell(request.mandant, artikel, art, menge, request.POST.get("bemerkung", "").strip(), request.user, ek=ek)
            if seriennummern:
                seriennummern_einlagern(request.mandant, artikel, chr(10).join(seriennummern), request.POST.get("bemerkung", "").strip())
        messages.success(request, "Gebucht.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("lager:artikel", artikel_id=artikel.pk)


@mit_mandant
@require_POST
def inventur_buchen(request, artikel_id):
    artikel = get_object_or_404(Artikel, pk=artikel_id)
    try:
        keine_leistung(artikel)
        gezaehlt = zahl(request.POST.get("gezaehlt"))
        if gezaehlt is None or gezaehlt < 0:
            raise ValueError("Gezählter Bestand fehlt.")
        buchung = inventur(request.mandant, artikel, gezaehlt, request.user)
        messages.success(request, f"Differenz {buchung.menge:+} gebucht." if buchung else "Keine Differenz.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("lager:artikel", artikel_id=artikel.pk)


@mit_mandant
@require_POST
def stamm(request, artikel_id):
    """Lagerplatz und Mindestbestand pro Mandant."""
    artikel = get_object_or_404(Artikel, pk=artikel_id)
    try:
        keine_leistung(artikel)
    except ValueError as fehler:
        messages.error(request, str(fehler))
        return redirect("lager:artikel", artikel_id=artikel.pk)
    daten, _ = ArtikelMandant.objects.get_or_create(artikel=artikel, mandant=request.mandant)
    daten.lagerplatz = request.POST.get("lagerplatz", "").strip()[:40]
    mindest = request.POST.get("mindestbestand", "").strip()
    daten.mindestbestand = int(mindest) if mindest.isdigit() else None
    daten.save()
    messages.success(request, "Gespeichert.")
    return redirect("lager:artikel", artikel_id=artikel.pk)


@mit_mandant
@require_POST
def umbuchung(request, artikel_id):
    artikel = get_object_or_404(Artikel, pk=artikel_id)
    try:
        keine_leistung(artikel)
        ziel = get_object_or_404(Mandant, pk=request.POST.get("nach"), aktiv=True)
        umbuchen(request.mandant, ziel, artikel, zahl(request.POST.get("menge"), Decimal("0")), request.user,
                 zeilen(request.POST.get("seriennummern")))
        messages.success(request, f"Nach {ziel.kurzname} umgebucht.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("lager:artikel", artikel_id=artikel.pk)


@mit_mandant
@require_POST
def reparatur_buchen(request, artikel_id):
    """Reparaturbestand abbauen: repariert in den Lagerbestand oder ausbuchen (Schrott, Rückgabe an den Lieferanten)."""
    artikel = get_object_or_404(Artikel, pk=artikel_id)
    try:
        keine_leistung(artikel)
        menge = zahl(request.POST.get("menge"), Decimal("0"))
        bemerkung = request.POST.get("bemerkung", "").strip()[:200]
        aktion = request.POST.get("aktion")
        if aktion == "lager":
            reparatur_umbuchen(request.mandant, artikel, menge, bemerkung, request.user)
            messages.success(request, "In den Lagerbestand umgebucht.")
        elif aktion == "ausbuchen":
            reparatur_ausbuchen(request.mandant, artikel, menge, bemerkung, request.user)
            messages.success(request, "Aus dem Reparaturbestand ausgebucht.")
        else:
            raise ValueError("Diese Buchungsart ist hier nicht erlaubt.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("lager:artikel", artikel_id=artikel.pk)


@mit_mandant
@require_POST
def seriennummer_einlagern(request, seriennummer_id):
    sn = get_object_or_404(Seriennummer.objects.select_related("position__beleg"), pk=seriennummer_id, mandant=request.mandant)
    try:
        seriennummer_wieder_einlagern(sn)
        messages.success(request, f"Seriennummer {sn.nummer} ist wieder im Lager. Der Bestand wurde nicht verändert.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("lager:artikel", artikel_id=sn.artikel_id)


@mit_mandant
def seriennummer_suche(request):
    q = request.GET.get("q", "").strip()
    treffer = Seriennummer.objects.filter(mandant=request.mandant, nummer__icontains=q).select_related(
        "artikel", "position__beleg__kunde", "wareneingang__lieferant")[:100] if q else []
    from apps.werkstatt.models import Reparatur
    reparaturen = Reparatur.objects.filter(mandant=request.mandant, seriennummer__icontains=q).select_related("kunde")[:50] if q else []
    return render(request, "lager/seriennummern.html", {"q": q, "treffer": treffer, "reparaturen": reparaturen})


@mit_mandant
@require_POST
def position_seriennummern(request, position_id):
    position = get_object_or_404(Position.objects.select_related("beleg", "artikel"), pk=position_id,
                                 beleg__mandant=request.mandant)
    try:
        if not position.artikel_id:
            raise ValueError("Nur bei Artikelpositionen.")
        position.beleg.stand_pruefen()
        seriennummern_zuordnen(position, request.POST.get("seriennummern", ""))
        messages.success(request, "Seriennummern gespeichert.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    from apps.verkauf.vorgang import aktiv_melden
    aktiv_melden(position.beleg)  # nicht gespeicherter Beleg: Seriennummern erfassen zählt als Aktivität
    return redirect("verkauf:beleg", beleg_id=position.beleg_id)


@mit_mandant
@require_POST
def gutschrift_retoure(request, beleg_id):
    beleg = get_object_or_404(Beleg, pk=beleg_id, mandant=request.mandant)
    try:
        beleg.vorlaeufig_sperre("Die Retoure geht")
        anzahl = retoure_aus_gutschrift(beleg, request.user)
        messages.success(request, f"{anzahl} Artikel ins Lager zurückgebucht.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("verkauf:beleg", beleg_id=beleg.pk)


def _inventur_zeilen(request):
    """Zeilen der Zählliste nach Suche, Kategorie und Haken „Nicht aktiv“ (ganze Liste, ohne Blättern)."""
    summen = {s["artikel"]: s["s"] for s in Lagerbewegung.objects.filter(mandant=request.mandant)
              .values("artikel").annotate(s=Sum("menge"))}
    plaetze = {d.artikel_id: d.lagerplatz for d in ArtikelMandant.objects.filter(mandant=request.mandant)}
    q = request.GET.get("q", "").strip()
    kategorie = request.GET.get("kategorie", "")
    nicht_aktiv = request.GET.get("nicht_aktiv") == "1"
    lagerartikel = Artikel.objects.filter(typ="A")
    alle = lagerartikel.filter(pk__in=[a for a, s in summen.items() if s])
    artikel = nach_kategorie(suche(q, lagerartikel, request.mandant) if q else alle, kategorie).filter(nicht_aktiv=nicht_aktiv)
    zeilen_ = sorted(({"artikel": a, "soll": summen.get(a.pk) or Decimal("0"), "platz": plaetze.get(a.pk, "")}
                      for a in artikel.select_related("kategorie")),
                     key=lambda z: (z["artikel"].nummer.lower() != q.lower(), z["platz"], z["artikel"].nummer))
    return zeilen_, q, kategorie, nicht_aktiv


def _inventur_ausgabe(request, ausgabe, zeilen_, q, kategorie, nicht_aktiv):
    """Zählliste drucken (PDF, nur die Liste) bzw. als CSV/Excel exportieren (Wunsch des Nutzers 26.11.2026)."""
    from django.http import HttpResponse

    from .inventur_datei import csv_export, xlsx_export, zaehlliste_pdf
    filter_text = " · ".join(t for t in (
        f"Suche „{q}“" if q else "",
        f"Kategorie {Kategorie.objects.filter(pk=kategorie).first()}" if kategorie.isdigit() else "",
        "nur nicht aktive Artikel" if nicht_aktiv else "") if t)
    name = f"zaehlliste-{request.mandant.kurzname}-{timezone.localdate():%Y-%m-%d}".lower()
    if ausgabe == "pdf":
        antwort = HttpResponse(zaehlliste_pdf(zeilen_, request.mandant, filter_text), content_type="application/pdf")
        antwort["Content-Disposition"] = f'inline; filename="{name}.pdf"'
    elif ausgabe == "csv":
        antwort = HttpResponse(csv_export(zeilen_), content_type="text/csv; charset=utf-8")
        antwort["Content-Disposition"] = f'attachment; filename="{name}.csv"'
    else:
        antwort = HttpResponse(xlsx_export(zeilen_, request.mandant),
                               content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        antwort["Content-Disposition"] = f'attachment; filename="{name}.xlsx"'
    return antwort


@mit_mandant
@require_POST
def inventur_import(request):
    """Gezählte Mengen aus CSV/Excel: zeigt eine Vorschau mit Soll, gezählt und Differenz; gebucht wird erst dort
    über „Differenzen buchen“ (derselbe Weg wie in der Zählliste, mit Prüfung auf Buchungen seit dem Einlesen)."""
    from .inventur_datei import InventurImportFehler, import_lesen
    datei = request.FILES.get("datei")
    if datei is None:
        messages.error(request, "Bitte eine CSV- oder Excel-Datei auswählen.")
        return redirect("lager:inventur_liste")
    try:
        mengen, fehler, anzahl = import_lesen(datei.name, datei.read())
    except InventurImportFehler as f:
        messages.error(request, str(f))
        return redirect("lager:inventur_liste")
    gefunden = {a.nummer.lower(): a for a in Artikel.objects.filter(nummer__in=list(mengen))}
    for n in [n for n in mengen if n.lower() not in gefunden]:  # Groß-/Kleinschreibung der Datei egal
        a = Artikel.objects.filter(nummer__iexact=n).first()
        if a is not None:
            gefunden[n.lower()] = a
    je_artikel = {}
    for nummer, menge in mengen.items():
        a = gefunden.get(nummer.lower())
        if a is None:
            fehler.append(f"{nummer}: Artikel nicht gefunden")
        elif a.typ != "A":
            fehler.append(f"{nummer}: kein Lagerartikel (Leistung oder Gruppe), wird nicht gezählt")
        else:
            z = je_artikel.setdefault(a.pk, {"artikel": a, "gezaehlt": Decimal("0"), "zeilen": 0})
            z["gezaehlt"] += menge
            z["zeilen"] += anzahl.get(nummer, 1)
    zeilen_ = sorted(je_artikel.values(), key=lambda z: z["artikel"].nummer)
    for z in zeilen_:
        z["soll"] = bestand(request.mandant, z["artikel"])
        z["differenz"] = z["gezaehlt"] - z["soll"]
    return render(request, "lager/inventur_import.html", {
        "zeilen": zeilen_, "fehler": fehler, "dateiname": datei.name,
        "abweichungen": sum(1 for z in zeilen_ if z["differenz"])})


@mit_mandant
def inventur_liste(request):
    """Zählliste mit Erfassung: gezählte Mengen eintragen, Differenzen werden gebucht.
    Standard: nur aktive Artikel; Haken „Nicht aktiv“ zeigt nur die als nicht aktiv markierten.
    Ohne Suchbegriff stehen nur Artikel mit Bestand in der Liste (Zählliste zum Drucken). Mit Suchbegriff auch Artikel mit Bestand 0,
    damit sich ein Artikel einzählen lässt, der laut System nicht da ist; ein Treffer auf die Artikelnummer steht oben.
    Suche, Kategorie und dieser Haken grenzen nur die Anzeige ein; gebucht wird jede eingetragene Zählung,
    auch wenn der Artikel nach einem Filterwechsel gerade nicht angezeigt wird (die Maske trägt die Werte mit)."""
    lagerartikel = Artikel.objects.filter(typ="A")
    if request.method == "POST":
        gebucht = 0
        gesendet = [k[9:] for k, v in request.POST.items() if k.startswith("gezaehlt_") and k[9:].isdigit() and v.strip()]
        verworfen = []
        for a in lagerartikel.filter(pk__in=gesendet).order_by("nummer"):
            wert = request.POST.get(f"gezaehlt_{a.pk}", "").strip()
            if wert:
                try:
                    buchung, ersetzt = inventur_abschliessen(request.mandant, a, zahl(wert), request.user,
                                                             soll=zahl(request.POST.get(f"soll_{a.pk}")),
                                                             handy=zahl(request.POST.get(f"zaehlung_{a.pk}")))
                    gebucht += bool(buchung)
                    if ersetzt:
                        verworfen.append(a.nummer)
                except ValueError as fehler:
                    messages.error(request, f"{a.nummer}: {fehler}")
        messages.success(request, f"{gebucht} Differenzbuchung(en) erstellt.")
        if verworfen:
            messages.warning(request, "Die offene Handy-Zählung wurde durch die Zählliste ersetzt: " + ", ".join(verworfen))
        return redirect(request.get_full_path())
    zeilen_, q, kategorie, nicht_aktiv = _inventur_zeilen(request)
    ausgabe = request.GET.get("ausgabe", "")
    if ausgabe in ("pdf", "csv", "xlsx"):
        return _inventur_ausgabe(request, ausgabe, zeilen_, q, kategorie, nicht_aktiv)
    # Blättern wie in allen Tabellen (Wunsch des Nutzers 20.11.2026); eingetragene Zählungen merkt sich die Seite im Browser
    seite, parameter = blaettern(request, zeilen_, 100)
    return render(request, "lager/inventur.html", {
        "zeilen": seite.object_list, "seite": seite, "parameter": parameter, "q": q, "kategorie": kategorie,
        "nicht_aktiv": nicht_aktiv, "kategorien": kategorien_baum(),
        "handy_offen": Zaehlung.objects.filter(mandant=request.mandant).count()})


# ---- Inventur am Handy (Auftrag 24.12.2026) ---------------------------------------------------------

HANDY_LISTE = 30  # zuletzt gezählte Positionen auf der Zählseite


def _handy_liste(mandant) -> dict:
    offen = Zaehlung.objects.filter(mandant=mandant).select_related("artikel", "benutzer")
    return {"zaehlungen": offen[:HANDY_LISTE], "zaehlungen_gesamt": offen.count()}


def _handy_liste_html(request) -> str:
    return render_to_string("lager/_zaehlungen.html", _handy_liste(request.mandant), request=request)


def _handy_artikel(mandant, a) -> dict:
    """Angaben zum gescannten Artikel; „codes“ = was beim nächsten Scan als derselbe Artikel zählt."""
    daten = ArtikelMandant.objects.filter(artikel=a, mandant=mandant).first()
    z = Zaehlung.objects.filter(artikel=a, mandant=mandant).first()
    soll = bestand(mandant, a)
    hinweise = []
    if a.nicht_aktiv:
        hinweise.append("Artikel ist nicht aktiv.")
    if z is not None and z.soll != soll:
        hinweise.append("Der Bestand hat sich seit der ersten Zählung geändert – Zählung unten verwerfen und neu zählen.")
    return {"id": a.pk, "nummer": a.nummer, "bezeichnung": a.bezeichnung, "platz": daten.lagerplatz if daten else "",
            "gezaehlt": _mengentext(z.menge if z else Decimal("0")), "soll": _mengentext(soll), "hinweis": " ".join(hinweise),
            "codes": [w.strip().lower() for w in [a.nummer, *[getattr(a, f) for f in KENNUNGEN]] if w.strip()]}


def _mengentext(menge) -> str:
    return f"{menge.normalize():f}".replace(".", ",")


def _mandant_passt(request) -> bool:
    """Wurde in einem anderen Tab der Mandant gewechselt, darf nichts beim falschen Mandanten landen."""
    return request.POST.get("mandant") == str(request.mandant.pk)


MANDANT_GEWECHSELT = "Der Mandant wurde gewechselt – bitte die Seite neu laden. Nichts gespeichert."


@mit_mandant
def inventur_handy(request):
    """Zählmaske fürs Handy: Scanfeld (Kamera, Handscanner oder Tastatur), Menge, zuletzt gezählte Positionen."""
    return render(request, "lager/inventur_handy.html", _handy_liste(request.mandant))


@mit_mandant
def inventur_handy_artikel(request):
    """Code (oder gewählter Artikel) nachschlagen. Bucht und speichert nichts."""
    pk = request.GET.get("artikel", "")
    code = request.GET.get("code", "").strip()
    if pk.isdigit():
        treffer = list(Artikel.objects.filter(pk=pk, typ="A"))
    else:
        treffer = artikel_zum_code(code)
    if not treffer:
        return JsonResponse({"ok": False, "meldung": f"Unbekannter Code „{code}“ – kein Lagerartikel. Nichts gezählt."})
    if len(treffer) > 1:
        return JsonResponse({"ok": False, "meldung": f"„{code}“ passt zu mehreren Artikeln – bitte wählen.",
                             "auswahl": [{"id": a.pk, "text": f"{a.nummer} – {a.bezeichnung}"} for a in treffer]})
    return JsonResponse({"ok": True, "artikel": _handy_artikel(request.mandant, treffer[0])})


@mit_mandant
@require_POST
def inventur_handy_zaehlen(request):
    """Menge zur offenen Zählung addieren."""
    if not _mandant_passt(request):
        return JsonResponse({"ok": False, "meldung": MANDANT_GEWECHSELT})
    pk = request.POST.get("artikel", "")
    a = Artikel.objects.filter(pk=pk).first() if pk.isdigit() else None
    if a is None:
        return JsonResponse({"ok": False, "meldung": "Artikel nicht gefunden. Nichts gezählt."})
    try:
        z = zaehlung_addieren(request.mandant, a, zahl(request.POST.get("menge")), request.user)
    except ValueError as fehler:
        return JsonResponse({"ok": False, "meldung": str(fehler)})
    return JsonResponse({"ok": True, "meldung": f"{a.nummer}: gespeichert, jetzt {_mengentext(z.menge)} gezählt.",
                         "artikel": _handy_artikel(request.mandant, a), "liste": _handy_liste_html(request)})


@mit_mandant
@require_POST
def inventur_handy_korrigieren(request):
    """Gezählte Menge einer Zeile ändern oder die Zählung verwerfen (aktion=verwerfen)."""
    if not _mandant_passt(request):
        return JsonResponse({"ok": False, "meldung": MANDANT_GEWECHSELT})
    pk = request.POST.get("zaehlung", "")
    z = Zaehlung.objects.filter(pk=pk, mandant=request.mandant).select_related("artikel").first() if pk.isdigit() else None
    try:
        if z is None:
            raise ValueError("Diese Zählung gibt es nicht mehr (schon gebucht oder verworfen).")
        verwerfen = request.POST.get("aktion") == "verwerfen"
        menge = None
        if not verwerfen:
            menge = zahl(request.POST.get("menge"))
            if menge is None:
                raise ValueError("Menge fehlt.")
        zaehlung_korrigieren(request.mandant, z, menge, zahl(request.POST.get("alt")), request.user)
    except ValueError as fehler:
        return JsonResponse({"ok": False, "meldung": str(fehler), "liste": _handy_liste_html(request)})
    text = "Zählung verworfen." if verwerfen else f"gezählt jetzt {_mengentext(menge)}."
    return JsonResponse({"ok": True, "meldung": f"{z.artikel.nummer}: {text}", "liste": _handy_liste_html(request)})


@mit_mandant
def inventur_handy_pruefen(request):
    """Alle offenen Handy-Zählungen mit Differenz; gebucht wird über dieselbe Vorschau und denselben Weg wie beim Einlesen."""
    zeilen_ = []
    for z in Zaehlung.objects.filter(mandant=request.mandant).select_related("artikel").order_by("artikel__nummer"):
        jetzt = bestand(request.mandant, z.artikel)
        zeilen_.append({"artikel": z.artikel, "soll": z.soll, "gezaehlt": z.menge, "differenz": z.menge - z.soll,
                        "handy": z.menge, "geaendert": jetzt != z.soll})
    return render(request, "lager/inventur_import.html", {
        "zeilen": zeilen_, "handy": True, "abweichungen": sum(1 for z in zeilen_ if z["differenz"])})


@mit_mandant
def artikel_details(request):
    """Angaben für den Detailbereich des Auswahlfensters (Wunsch des Nutzers 19.11.2026): Hauptbild, Herstellernummer, Hersteller,
    EAN, Kategorie und Online-Status. Eigener Artikel über ?nummer=…, Preislistenartikel über ?pl=…"""
    from django.http import JsonResponse
    from apps.stammdaten.models import Preislistenartikel
    pl = request.GET.get("pl", "")
    if pl.isdigit():
        e = get_object_or_404(Preislistenartikel.objects.select_related("lieferant"), pk=pl)
        return JsonResponse({"bild": "", "felder": [
            ["Herstellernummer", e.herstellernummer], ["Hersteller", e.hersteller], ["EAN", e.ean],
            ["Kategorie", e.kategorie and f"{e.kategorie} (laut {e.lieferant.kurz})"], ["Online", "– (Preislistenartikel)"],
            ["Lieferant", f"{e.lieferant.kurz}, Bestand {e.bestand if e.bestand is not None else 'unbekannt'}"]]})
    a = get_object_or_404(Artikel.objects.select_related("hersteller", "kategorie"), nummer=request.GET.get("nummer", ""))
    bild = a.bilder.order_by("position", "pk").first()
    url = ""
    if bild is not None:
        datei = bild.vorschau or bild.bild
        url = datei.url if datei else ""
    if a.nicht_aktiv:
        online = "nicht aktiv"
    elif not a.online:
        online = "offline"
    elif Artikel.objects.filter(pk=a.pk).shop_sichtbar().exists():
        online = "online"
    else:
        online = "online-Haken gesetzt, aber alle Kategorien offline"
    kategorien = [str(k) for k in ([a.kategorie] if a.kategorie_id else []) + list(a.weitere_kategorien.all())]
    return JsonResponse({"bild": url, "felder": [
        ["Herstellernummer", a.herstellernummer], ["Hersteller", a.hersteller.name if a.hersteller_id else ""], ["EAN", a.ean],
        ["Kategorie", " · ".join(kategorien)], ["Online", online],
        ["Erweiterte Bezeichnung", a.bezeichnung_erweitert.strip()]]})  # Wunsch des Nutzers 19.11.2026
