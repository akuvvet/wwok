"""Seite „Auswertungen“ je Mandant (Auftrag 24.12.2026): Rohertrag, Ladenhüter, Kunden ohne Umsatz, Vorjahresvergleich.

Fachliche Festlegungen (dieselben Zahlen wie Dashboard und Tab „Kalkulation“ am Beleg):
- Umsatz (netto) = abgeschlossene Rechnungen minus abgeschlossene Gutschriften nach Belegdatum (dashboard.umsatzbelege).
- Wareneinsatz = Menge × EK wie in Beleg.kalkulation(): Preislistenartikel mit ihrem Preislisten-EK, sonst der EK des Artikels
  (Leistungen: Kosten), Gruppen über ihre Unterpositionen, je Position auf den Cent gerundet. Seit 0.62.51 gilt der beim
  Abschluss festgeschriebene EK der Position (Position.ek_fest); nur Altbelege ohne ihn rechnen mit dem EK von heute.
  Positionen ohne EK zählen mit 0 € und werden mit * markiert.
- Gutschrift: mindert den Umsatz. Der Wareneinsatz sinkt nur, wenn Ware zurückkommt (Spalte B nicht „keine Ware zurück“).
- Je Artikel und Warengruppe zählt der Netto-Betrag der Positionen wie bei den Top-Artikeln des Dashboards; Versand, Verpackung,
  Versicherung und Rundung stehen in einer eigenen Zeile, damit die Summe dem Umsatz entspricht.
Zugriff wie Dashboard und Tab „Kalkulation“: jeder angemeldete Benutzer mit gewähltem Mandanten.
Alle zeitabhängigen Funktionen nehmen „heute“ als Parameter (Tests).
"""
import io
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from django.contrib import messages
from django.db.models import Count, DecimalField, Exists, ExpressionWrapper, F, Max, OuterRef, Subquery, Sum, Value, Case, When
from django.db.models.functions import TruncMonth
from django.http import HttpResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from apps.lager.models import Bewegungsart, Lagerbewegung
from apps.lager.views import kategorien_baum
from apps.stammdaten.models import Artikel, Artikeltyp, Kunde, Preislistenartikel, ek_je_artikel
from apps.verkauf.models import Beleg, Belegart, Position, Ruecknahme, runden
from apps.verkauf.views import mit_mandant

from .dashboard import CENT, MONATE, NETTO_MIT_VORZEICHEN, UMSATZ_ARTEN, monatsende, umsatz, umsatzbelege

NULL = Decimal("0")
HUNDERT = Decimal("100")
BERICHTE = (("kunden", "Rohertrag je Kunde"), ("artikel", "Rohertrag je Artikel"), ("warengruppen", "Rohertrag je Warengruppe"),
            ("ladenhueter", "Ladenhüter"), ("inaktiv", "Kunden ohne Umsatz"), ("vorjahr", "Vorjahresvergleich"))
MIT_ZEITRAUM = ("kunden", "artikel", "warengruppen", "vorjahr")
STANDARD_TAGE = 180
STANDARD_MONATE = 6
MAX_ANZEIGE = 1000  # mehr Zeilen machen den Browser träge; Summenzeile und Excel enthalten alle
VERKAUF_ARTEN = (Belegart.RECHNUNG, Belegart.LIEFERSCHEIN, Belegart.NACHLIEFERSCHEIN)
NEBENKOSTEN_ZEILE = "Versand, Verpackung, Versicherung und Rundung"


# --- Zeiträume -----------------------------------------------------------------------------------------------------

def schnellwahl(heute) -> list:
    """(Kennung, Text, von, bis) für die Knöpfe über der Tabelle."""
    vm_bis = heute.replace(day=1) - timedelta(days=1)
    return [("monat", "Dieser Monat", heute.replace(day=1), heute),
            ("vormonat", "Letzter Monat", vm_bis.replace(day=1), vm_bis),
            ("jahr", "Dieses Jahr", date(heute.year, 1, 1), heute),
            ("vorjahr", "Letztes Jahr", date(heute.year - 1, 1, 1), date(heute.year - 1, 12, 31))]


def monate_zurueck(tag: date, monate: int) -> date:
    """Derselbe Tag n Monate früher; gibt es ihn nicht (31.03. − 1), der Monatsletzte."""
    nummer = tag.year * 12 + tag.month - 1 - monate
    anfang = date(nummer // 12, nummer % 12 + 1, 1)
    return anfang.replace(day=min(tag.day, monatsende(anfang).day))


def vorjahreszeitraum(von: date, bis: date):
    """Derselbe Zeitraum ein Jahr früher; ein Monatsende bleibt Monatsende (Februar im Schaltjahr)."""
    ende = monate_zurueck(bis, 12)
    if bis == monatsende(bis):
        ende = monatsende(ende)
    return monate_zurueck(von, 12), ende


# --- Umsatz und Wareneinsatz ---------------------------------------------------------------------------------------

def _positionen(mandant, von, bis):
    return Position.objects.filter(beleg__mandant=mandant, beleg__abgeschlossen=True, beleg__art__in=UMSATZ_ARTEN,
                                   beleg__belegdatum__gte=von, beleg__belegdatum__lte=bis).order_by()


def wareneinsatz(mandant, von, bis, felder) -> dict:
    """{Schlüssel (Werte der `felder`): [Wareneinsatz, unvollständig]}. `felder` gelten für die Kopfposition: „beleg__…“,
    „monat“ (Belegmonat), „artikel_id“, „preisliste_artikel_id“; bei Gruppen zählen die Unterpositionen zum Gruppenkopf.
    Die Datenbank fasst gleiche Positionen zusammen, der EK wird einmal je Artikel ermittelt."""
    basis = _positionen(mandant, von, bis)
    if "monat" in felder:
        basis = basis.annotate(monat=TruncMonth("beleg__belegdatum"))
    ek_felder = ("artikel_id", "preisliste_artikel_id", "ruecknahme", "beleg__art", "ek_fest")
    hat_teile = Exists(Position.objects.filter(gruppe=OuterRef("pk")))
    # gleiche Menge zusammen: so wird wie in der Kalkulation je Position gerundet
    einzeln = list(basis.filter(gruppe__isnull=True).exclude(hat_teile)
                   .values(*dict.fromkeys((*felder, *ek_felder, "menge"))).annotate(n=Count("pk")))
    kopf = [f if f == "monat" or f.startswith("beleg__") else f"gruppe__{f}" for f in felder]
    teile = list(basis.filter(gruppe__isnull=False).values(*dict.fromkeys(("gruppe_id", *kopf, *ek_felder)))
                 .annotate(stueck=Sum("menge")))
    ids = {z["artikel_id"] for z in einzeln + teile if z["artikel_id"] and not z["preisliste_artikel_id"] and z["ek_fest"] is None}
    artikel_ek = {pk: ek for pk, (ek, _) in ek_je_artikel(
        Artikel.objects.filter(pk__in=ids, typ__in=(Artikeltyp.A, Artikeltyp.G, Artikeltyp.L))).items()}
    liste_ek = dict(Preislistenartikel.objects.filter(
        pk__in={z["preisliste_artikel_id"] for z in einzeln + teile if z["preisliste_artikel_id"] and z["ek_fest"] is None}
    ).values_list("pk", "ek"))

    def je_einheit(z):
        """(EK je Einheit mit Vorzeichen, zählt?) – „keine Ware zurück“ auf der Gutschrift bringt keinen Wareneinsatz zurück."""
        gutschrift = z["beleg__art"] == Belegart.GUTSCHRIFT
        if gutschrift and z["ruecknahme"] == Ruecknahme.KEINE:
            return NULL, False
        if z["ek_fest"] is not None:  # beim Abschluss festgeschrieben (Entscheidung des Nutzers 28.12.2026)
            ek = z["ek_fest"]
        else:
            ek = liste_ek.get(z["preisliste_artikel_id"]) if z["preisliste_artikel_id"] else artikel_ek.get(z["artikel_id"])
        return (None if ek is None else -ek if gutschrift else ek), True

    summen = {}

    def buchen(schluessel, ek, fehlt):
        eintrag = summen.setdefault(schluessel, [NULL, False])
        eintrag[0] += ek
        eintrag[1] = eintrag[1] or fehlt

    for z in einzeln:
        ek, zaehlt = je_einheit(z)
        fehlt = zaehlt and ek is None
        buchen(tuple(z[f] for f in felder), NULL if fehlt else runden(ek * z["menge"]) * z["n"], fehlt)
    gruppen = {}
    for z in teile:
        ek, zaehlt = je_einheit(z)
        g = gruppen.setdefault(z["gruppe_id"], [tuple(z[f] for f in kopf), NULL, False])
        if zaehlt and ek is None:
            g[2] = True
        else:
            g[1] += ek * z["stueck"]
    for schluessel, ek, fehlt in gruppen.values():
        buchen(schluessel, runden(ek), fehlt)
    return summen


def prozent(zaehler, nenner):
    """Wie in der Kalkulation: None ohne Nenner."""
    return (zaehler / nenner * HUNDERT).quantize(CENT, rounding=ROUND_HALF_UP) if nenner else None


def _ertrag(zeile, umsatz_netto, einsatz, luecke) -> dict:
    zeile.update(umsatz=umsatz_netto, einsatz=einsatz, rohertrag=umsatz_netto - einsatz,
                 marge=prozent(umsatz_netto - einsatz, umsatz_netto), luecke=luecke)
    return zeile


def _ertrag_summe(zeilen) -> dict:
    summe = lambda feld: sum((z[feld] for z in zeilen), NULL)
    return _ertrag({}, summe("umsatz"), summe("einsatz"), any(z["luecke"] for z in zeilen))


# --- Berichte -------------------------------------------------------------------------------------------------------
# Jeder liefert {"spalten": [(Schlüssel, Titel, Art)], "zeilen": [dict], "summe": dict}; Art: text, geld, menge, prozent, datum, monat.

ERTRAG_SPALTEN = [("umsatz", "Umsatz netto", "geld"), ("einsatz", "Wareneinsatz", "geld"), ("rohertrag", "Rohertrag", "geld"),
                  ("marge", "Marge %", "prozent")]


def rohertrag_kunden(mandant, von, bis) -> dict:
    ek = wareneinsatz(mandant, von, bis, ("beleg__kunde_id",))
    zeilen = []
    for z in umsatzbelege(mandant, von, bis).values("kunde_id", "kunde__nummer", "kunde__name1").annotate(s=Sum(NETTO_MIT_VORZEICHEN)):
        einsatz, luecke = ek.get((z["kunde_id"],), (NULL, False))
        zeilen.append(_ertrag({"nummer": z["kunde__nummer"], "name": z["kunde__name1"],
                               "url": reverse("verkauf:kunde", args=[z["kunde_id"]])}, z["s"].quantize(CENT), einsatz, luecke))
    return {"spalten": [("nummer", "Kunden-Nr.", "text"), ("name", "Kunde", "text"), *ERTRAG_SPALTEN],
            "zeilen": zeilen, "summe": _ertrag_summe(zeilen)}


def _artikel_zeilen(mandant, von, bis) -> list:
    """Netto und Wareneinsatz je Artikel bzw. Preislistenartikel (ohne beides: freie Positionen), dazu die Restzeile, die die
    Summe auf den Umsatz der Belege bringt."""
    hundert = Value(HUNDERT)
    dez = DecimalField(max_digits=18, decimal_places=6)
    vorzeichen = Case(When(beleg__art=Belegart.GUTSCHRIFT, then=Value(Decimal("-1"))), default=Value(Decimal("1")), output_field=dez)
    # wie dashboard.top_artikel; geteilt wird zuletzt, sonst rechnet SQLite mit ganzen Zahlen
    netto = ExpressionWrapper(F("menge") * F("einzelpreis") * (hundert - F("rabatt_prozent")) * (hundert - F("beleg__rabatt_prozent"))
                              * Value(Decimal("0.0001")) * vorzeichen / F("preiseinheit"), output_field=dez)
    werte = {}

    def eintrag(artikel_id, liste_id):
        return werte.setdefault((artikel_id, None if artikel_id else liste_id), [NULL, NULL, NULL, False])

    for z in (_positionen(mandant, von, bis).filter(gruppe__isnull=True).values("artikel_id", "preisliste_artikel_id")
              .annotate(netto=Sum(netto), stueck=Sum(F("menge") * vorzeichen, output_field=dez))):
        e = eintrag(z["artikel_id"], z["preisliste_artikel_id"])
        e[0] += z["netto"]
        e[1] += z["stueck"]
    for (artikel_id, liste_id), (einsatz, luecke) in wareneinsatz(mandant, von, bis, ("artikel_id", "preisliste_artikel_id")).items():
        e = eintrag(artikel_id, liste_id)
        e[2] += einsatz
        e[3] = e[3] or luecke
    artikel = {a["pk"]: a for a in Artikel.objects.filter(pk__in=[a for a, _ in werte if a])
               .values("pk", "nummer", "bezeichnung", "typ", "kategorie_id", "leistungskategorie__name")}
    preisliste = {p.pk: p for p in Preislistenartikel.objects.filter(pk__in=[p for _, p in werte if p])}
    zeilen = []
    for (artikel_id, liste_id), (betrag, stueck, einsatz, luecke) in werte.items():
        a, p = artikel.get(artikel_id), preisliste.get(liste_id)
        zeile = {"nummer": a["nummer"] if a else p.nummer if p else "",
                 "name": a["bezeichnung"] if a else p.bezeichnung if p else "Freie Positionen (ohne Artikel)",
                 "url": reverse("lager:artikel", args=[artikel_id]) if a else None, "stueck": stueck.quantize(Decimal("0.001")),
                 "artikel": a, "preisliste": p}
        zeilen.append(_ertrag(zeile, betrag.quantize(CENT, rounding=ROUND_HALF_UP), einsatz, luecke))
    rest = umsatz(mandant, von, bis)["netto"].quantize(CENT) - sum((z["umsatz"] for z in zeilen), NULL)
    if rest:
        zeilen.append(_ertrag({"nummer": "", "name": NEBENKOSTEN_ZEILE, "url": None, "stueck": None, "artikel": None,
                               "preisliste": None}, rest, NULL, False))
    return zeilen


def rohertrag_artikel(mandant, von, bis) -> dict:
    zeilen = _artikel_zeilen(mandant, von, bis)
    return {"spalten": [("nummer", "Artikel-Nr.", "text"), ("name", "Artikel", "text"), ("stueck", "Menge", "menge"), *ERTRAG_SPALTEN],
            "zeilen": zeilen, "summe": _ertrag_summe(zeilen)}


def _warengruppe(zeile, pfade) -> str:
    a = zeile["artikel"]
    if a is None:
        if zeile["preisliste"] is not None:
            return "Preislistenartikel"
        return zeile["name"]  # freie Positionen bzw. Nebenkosten
    if a["typ"] == Artikeltyp.L:
        return "Leistung: " + a["leistungskategorie__name"] if a["leistungskategorie__name"] else "Leistungen ohne Kategorie"
    return pfade.get(a["kategorie_id"], "Ohne Kategorie")


def rohertrag_warengruppen(mandant, von, bis) -> dict:
    pfade = {k.pk: k.pfad for k in kategorien_baum()}
    gruppen = {}
    for z in _artikel_zeilen(mandant, von, bis):
        gruppen.setdefault(_warengruppe(z, pfade), []).append(z)
    zeilen = [{"name": name, **_ertrag_summe(teile)} for name, teile in gruppen.items()]
    return {"spalten": [("name", "Warengruppe", "text"), *ERTRAG_SPALTEN], "zeilen": zeilen, "summe": _ertrag_summe(zeilen)}


def _tag(zeitpunkt):
    return timezone.localtime(zeitpunkt).date() if zeitpunkt else None


def ladenhueter(mandant, tage, heute) -> dict:
    """Lagerartikel mit Bestand > 0, die seit `tage` Tagen nicht verkauft wurden: weder auf einer abgeschlossenen Rechnung bzw.
    einem Lieferschein (auch als Teil einer Gruppe) noch als Verkauf im Lager. Lagerwert mit dem EK wie in „Artikel & Bestand“."""
    grenze = heute - timedelta(days=tage)
    bewegungen = Lagerbewegung.objects.filter(mandant=mandant).order_by()
    bestand = {z["artikel_id"]: z["s"] for z in bewegungen.filter(artikel__typ=Artikeltyp.A).values("artikel_id")
               .annotate(s=Sum("menge")) if z["s"] and z["s"] > 0}
    verkauft = dict(Position.objects.filter(beleg__mandant=mandant, beleg__abgeschlossen=True, beleg__art__in=VERKAUF_ARTEN,
                                            artikel_id__in=list(bestand)).order_by().values("artikel_id")
                    .annotate(m=Max("beleg__belegdatum")).values_list("artikel_id", "m"))
    for artikel_id, zeitpunkt in (bewegungen.filter(art=Bewegungsart.VERKAUF, menge__lt=0, artikel_id__in=list(bestand))
                                  .values("artikel_id").annotate(m=Max("zeitpunkt")).values_list("artikel_id", "m")):
        verkauft[artikel_id] = max(filter(None, (verkauft.get(artikel_id), _tag(zeitpunkt))))
    ids = [pk for pk in bestand if verkauft.get(pk) is None or verkauft[pk] < grenze]
    zugang = dict(bewegungen.filter(menge__gt=0, artikel_id__in=ids).values("artikel_id").annotate(m=Max("zeitpunkt"))
                  .values_list("artikel_id", "m"))
    artikel = list(Artikel.objects.filter(pk__in=ids).order_by("nummer"))
    eks = ek_je_artikel(artikel)
    zeilen = []
    for a in artikel:
        ek = eks[a.pk][0]
        zeilen.append({"nummer": a.nummer, "name": a.bezeichnung, "url": reverse("lager:artikel", args=[a.pk]),
                       "bestand": bestand[a.pk], "ek": ek, "lagerwert": None if ek is None else runden(bestand[a.pk] * ek),
                       "verkauf": verkauft.get(a.pk), "zugang": _tag(zugang.get(a.pk)), "luecke": ek is None})
    summe = {"bestand": sum((z["bestand"] for z in zeilen), NULL), "lagerwert": sum((z["lagerwert"] or NULL for z in zeilen), NULL),
             "luecke": any(z["luecke"] for z in zeilen)}
    return {"spalten": [("nummer", "Artikel-Nr.", "text"), ("name", "Artikel", "text"), ("bestand", "Bestand", "menge"),
                        ("ek", "EK netto", "geld"), ("lagerwert", "Lagerwert", "geld"), ("verkauf", "Letzter Verkauf", "datum"),
                        ("zugang", "Letzter Zugang", "datum")], "zeilen": zeilen, "summe": summe}


def kunden_ohne_umsatz(mandant, monate, heute) -> dict:
    """Kunden mit früherer Rechnung, aber ohne Rechnung seit `monate` Monaten. Umsatz davor = die 12 Monate vor dem Stichtag."""
    stichtag = monate_zurueck(heute, monate)
    von, bis = monate_zurueck(stichtag, 12), stichtag - timedelta(days=1)
    letzte = dict(Beleg.objects.filter(mandant=mandant, abgeschlossen=True, art=Belegart.RECHNUNG, kunde__anonymisiert=False)
                  .order_by().values("kunde_id").annotate(m=Max("belegdatum")).filter(m__lt=stichtag).values_list("kunde_id", "m"))
    davor = dict(umsatzbelege(mandant, von, bis).filter(kunde_id__in=list(letzte)).values("kunde_id")
                 .annotate(s=Sum(NETTO_MIT_VORZEICHEN)).values_list("kunde_id", "s"))
    juengster = (Beleg.objects.filter(mandant=mandant, kunde=OuterRef("pk"), vorlaeufig=False)
                 .order_by("-belegdatum", "-pk").values("pk")[:1])
    kunden = list(Kunde.objects.filter(pk__in=list(letzte)).annotate(letzter_id=Subquery(juengster)).order_by("name1")
                  .values("pk", "nummer", "name1", "ort", "letzter_id"))
    belege = Beleg.objects.in_bulk([k["letzter_id"] for k in kunden if k["letzter_id"]])
    zeilen = []
    for k in kunden:
        b = belege.get(k["letzter_id"])
        zeilen.append({"nummer": k["nummer"], "name": k["name1"], "url": reverse("verkauf:kunde", args=[k["pk"]]), "ort": k["ort"],
                       "rechnung": letzte[k["pk"]], "beleg": f"{b.get_art_display()} {b.nummer or ''}".strip() if b else "",
                       "beleg_am": b.belegdatum if b else None, "umsatz": davor.get(k["pk"], NULL).quantize(CENT), "luecke": False})
    return {"spalten": [("nummer", "Kunden-Nr.", "text"), ("name", "Kunde", "text"), ("ort", "Ort", "text"),
                        ("rechnung", "Letzte Rechnung", "datum"), ("beleg", "Letzter Beleg", "text"), ("beleg_am", "Beleg vom", "datum"),
                        ("umsatz", "Umsatz 12 Monate davor", "geld")],
            "zeilen": zeilen, "summe": {"umsatz": sum((z["umsatz"] for z in zeilen), NULL)}, "davor": (von, bis)}


def _monatswerte(mandant, von, bis) -> dict:
    """{Monatsanfang: (Umsatz, Wareneinsatz, unvollständig)}"""
    ek = wareneinsatz(mandant, von, bis, ("monat",))
    netto = {z["m"]: z["s"] for z in umsatzbelege(mandant, von, bis).annotate(m=TruncMonth("belegdatum")).values("m")
             .annotate(s=Sum(NETTO_MIT_VORZEICHEN))}
    return {m: (netto.get(m, NULL).quantize(CENT), *ek.get((m,), (NULL, False))) for m in set(netto) | {s[0] for s in ek}}


def _veraenderung(jetzt, davor):
    return prozent(jetzt - davor, abs(davor))


def vorjahresvergleich(mandant, von, bis) -> dict:
    """Je Monat des Zeitraums Umsatz und Rohertrag gegen dieselben Tage ein Jahr früher."""
    jetzt = _monatswerte(mandant, von, bis)
    davor = _monatswerte(mandant, *vorjahreszeitraum(von, bis))

    def zeile(u, e, vu, ve, luecke):
        r, vr = u - e, vu - ve
        return {"umsatz": u, "vumsatz": vu, "dumsatz": _veraenderung(u, vu), "rohertrag": r, "vrohertrag": vr,
                "drohertrag": _veraenderung(r, vr), "marge": prozent(r, u), "vmarge": prozent(vr, vu), "einsatz": e, "veinsatz": ve,
                "luecke": luecke}

    zeilen, monat = [], von.replace(day=1)
    while monat <= bis:
        u, e, l = jetzt.get(monat, (NULL, NULL, False))
        vu, ve, vl = davor.get(monat.replace(year=monat.year - 1), (NULL, NULL, False))
        zeilen.append({"monat": monat, **zeile(u, e, vu, ve, l or vl)})
        monat = monatsende(monat) + timedelta(days=1)
    s = lambda feld: sum((z[feld] for z in zeilen), NULL)
    return {"spalten": [("monat", "Monat", "monat"), ("umsatz", "Umsatz", "geld"), ("vumsatz", "Umsatz Vorjahr", "geld"),
                        ("dumsatz", "Umsatz ±%", "prozent"), ("rohertrag", "Rohertrag", "geld"),
                        ("vrohertrag", "Rohertrag Vorjahr", "geld"), ("drohertrag", "Rohertrag ±%", "prozent"),
                        ("marge", "Marge %", "prozent"), ("vmarge", "Marge Vorjahr %", "prozent")],
            "zeilen": zeilen, "summe": zeile(s("umsatz"), s("einsatz"), s("vumsatz"), s("veinsatz"), any(z["luecke"] for z in zeilen))}


STANDARD_SORTIERUNG = {"kunden": "-rohertrag", "artikel": "-rohertrag", "warengruppen": "-rohertrag", "ladenhueter": "-lagerwert",
                       "inaktiv": "-umsatz", "vorjahr": "monat"}


def sortieren(zeilen, sort) -> list:
    """„feld“ aufsteigend, „-feld“ absteigend; Zeilen ohne Wert stehen immer am Ende."""
    feld, absteigend = sort.lstrip("-"), sort.startswith("-")
    mit = [z for z in zeilen if z.get(feld) not in (None, "")]
    ohne = [z for z in zeilen if z.get(feld) in (None, "")]
    schluessel = lambda z: z[feld].lower() if isinstance(z[feld], str) else z[feld]
    return sorted(mit, key=schluessel, reverse=absteigend) + ohne


# --- Excel ----------------------------------------------------------------------------------------------------------

def monatsname(tag) -> str:
    return f"{MONATE[tag.month - 1]} {tag.year}"


def xlsx_bericht(titel, bericht, hinweise) -> bytes:
    """Die angezeigten Spalten in der gewählten Sortierung mit Summenzeile; Hinweise auf einem zweiten Blatt."""
    from openpyxl import Workbook
    from openpyxl.styles import Font
    formate = {"geld": "#,##0.00", "prozent": "#,##0.00", "menge": "#,##0.###", "datum": "DD.MM.YYYY"}
    buch = Workbook()
    blatt = buch.active
    blatt.title = titel[:31]
    spalten = bericht["spalten"]

    def zeile_schreiben(nr, werte, fett=False):
        for i, ((_, _, art), wert) in enumerate(zip(spalten, werte), start=1):
            if art == "monat" and isinstance(wert, date):
                wert = monatsname(wert)
            zelle = blatt.cell(row=nr, column=i, value=wert)
            if isinstance(wert, str):
                zelle.data_type = "s"  # Namen mit „=“ am Anfang sind Text, keine Formel
            elif art in formate:
                zelle.number_format = formate[art]
            if fett:
                zelle.font = Font(bold=True)

    zeile_schreiben(1, [name for _, name, _ in spalten], fett=True)
    for nr, z in enumerate(bericht["zeilen"], start=2):
        zeile_schreiben(nr, [z.get(k) for k, _, _ in spalten])
    summe = [bericht["summe"].get(k) for k, _, _ in spalten]
    summe[0] = "Summe"
    zeile_schreiben(len(bericht["zeilen"]) + 2, summe, fett=True)
    for i, (_, _, art) in enumerate(spalten, start=1):
        blatt.column_dimensions[blatt.cell(row=1, column=i).column_letter].width = 45 if art == "text" and i == 2 else 18
    blatt.freeze_panes = "A2"
    info = buch.create_sheet("Hinweise")
    for nr, text in enumerate(hinweise, start=1):
        info.cell(row=nr, column=1, value=text).data_type = "s"
    info.column_dimensions["A"].width = 120
    puffer = io.BytesIO()
    buch.save(puffer)
    return puffer.getvalue()


# --- Seite ----------------------------------------------------------------------------------------------------------

def _datum(text):
    try:
        tag = date.fromisoformat(text)
    except (TypeError, ValueError):
        return None
    return tag if 1990 <= tag.year <= 2100 else None


def _zahl(text, standard, hoechstens) -> int:
    try:
        wert = int(text)
    except (TypeError, ValueError):
        return standard
    return wert if 1 <= wert <= hoechstens else standard


def _hinweise(name, zeitraum, tage, monate, ergebnis) -> list:
    hinweise = []
    if name in MIT_ZEITRAUM:
        hinweise += [f"Zeitraum: {zeitraum[0]:%d.%m.%Y} – {zeitraum[1]:%d.%m.%Y}",
                     "Umsatz: abgeschlossene Rechnungen minus Gutschriften, netto, nach Belegdatum (wie im Dashboard).",
                     "Wareneinsatz: mit dem heutigen EK wie im Tab „Kalkulation“ – der EK wird nicht an der Belegposition gespeichert.",
                     "Gutschriften mit „keine Ware zurück“ mindern den Umsatz, nicht den Wareneinsatz. * = bei mindestens einer "
                     "Position fehlt der EK, der Rohertrag ist dort zu hoch."]
    if name == "vorjahr":
        von, bis = vorjahreszeitraum(*zeitraum)
        hinweise.append(f"Vorjahr: {von:%d.%m.%Y} – {bis:%d.%m.%Y}; Wareneinsatz ebenfalls mit dem heutigen EK.")
    if name == "ladenhueter":
        hinweise.append(f"Lagerartikel mit Bestand, seit mehr als {tage} Tagen ohne Verkauf (Rechnung, Lieferschein, Lagerbuchung). "
                        "Lagerwert mit dem EK wie in „Artikel & Bestand“; * = ohne EK.")
    if name == "inaktiv":
        von, bis = ergebnis["davor"]
        hinweise.append(f"Kunden ohne Rechnung seit {monate} Monaten. Umsatz davor: {von:%d.%m.%Y} – {bis:%d.%m.%Y}.")
    return hinweise


@mit_mandant
def auswertungen(request):
    mandant, heute = request.mandant, timezone.localdate()
    g = request.GET
    name = g.get("bericht") if g.get("bericht") in dict(BERICHTE) else BERICHTE[0][0]
    von, bis = date(heute.year, 1, 1), heute
    if g.get("von") or g.get("bis"):
        a, b = _datum(g.get("von")), _datum(g.get("bis"))
        if a and b and a <= b:
            von, bis = a, b
        else:
            messages.error(request, "Zeitraum ungültig: „von“ und „bis“ als Datum eintragen, „von“ darf nicht nach „bis“ liegen.")
    tage = _zahl(g.get("tage"), STANDARD_TAGE, 3650)
    monate = _zahl(g.get("monate"), STANDARD_MONATE, 120)
    ergebnis = {"kunden": lambda: rohertrag_kunden(mandant, von, bis),
                "artikel": lambda: rohertrag_artikel(mandant, von, bis),
                "warengruppen": lambda: rohertrag_warengruppen(mandant, von, bis),
                "ladenhueter": lambda: ladenhueter(mandant, tage, heute),
                "inaktiv": lambda: kunden_ohne_umsatz(mandant, monate, heute),
                "vorjahr": lambda: vorjahresvergleich(mandant, von, bis)}[name]()
    sort = g.get("sort", "")
    if sort.lstrip("-") not in [k for k, _, _ in ergebnis["spalten"]]:
        sort = STANDARD_SORTIERUNG[name]
    ergebnis["zeilen"] = sortieren(ergebnis["zeilen"], sort)
    titel = dict(BERICHTE)[name]
    hinweise = _hinweise(name, (von, bis), tage, monate, ergebnis)
    if g.get("export") == "xlsx":
        antwort = HttpResponse(xlsx_bericht(titel, ergebnis, [f"{titel} – {mandant.firmenname}", f"Stand {heute:%d.%m.%Y}", *hinweise]),
                               content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        datei = f"auswertung-{name}-{slugify(mandant.kurzname)}-{heute:%Y-%m-%d}.xlsx"
        antwort["Content-Disposition"] = f'attachment; filename="{datei}"'
        return antwort

    def adresse(**neu):
        werte = {"bericht": name, "von": von.isoformat(), "bis": bis.isoformat(), "tage": tage, "monate": monate, **neu}
        return "?" + "&".join(f"{k}={v}" for k, v in werte.items())

    spalten = [{"titel": t, "art": art, "url": adresse(sort="-" + k if sort == k else k),
                "pfeil": ("▼" if sort.startswith("-") else "▲") if sort.lstrip("-") == k else ""} for k, t, art in ergebnis["spalten"]]

    def zellen(z):
        return [{"wert": monatsname(z[k]) if art == "monat" and z.get(k) else z.get(k), "art": art,
                 "url": z.get("url") if k == "name" else None, "stern": bool(z.get("luecke")) and k in ("rohertrag", "lagerwert")}
                for k, _, art in ergebnis["spalten"]]

    return render(request, "kern/auswertungen.html", {
        "bericht": name, "titel": titel, "von": von, "bis": bis, "tage": tage, "monate": monate, "sort": sort,
        "berichte": [{"name": k, "titel": t, "url": adresse(bericht=k), "aktiv": k == name} for k, t in BERICHTE],
        "schnell": [{"text": t, "url": adresse(von=a.isoformat(), bis=b.isoformat(), sort=sort), "aktiv": (a, b) == (von, bis)}
                    for _, t, a, b in schnellwahl(heute)],
        "mit_zeitraum": name in MIT_ZEITRAUM, "spalten": spalten, "hinweise": hinweise,
        "zeilen": [zellen(z) for z in ergebnis["zeilen"][:MAX_ANZEIGE]], "anzahl": len(ergebnis["zeilen"]),
        "gekuerzt": len(ergebnis["zeilen"]) > MAX_ANZEIGE, "max_anzeige": MAX_ANZEIGE,
        "summe": zellen({**ergebnis["summe"], "name": None}), "excel": adresse(sort=sort, export="xlsx")})
