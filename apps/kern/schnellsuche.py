"""Schnellbedienung (Strg+K): Treffer über Kunden, Artikel, Belege, Lieferanten, Bestellungen und Werkstattaufträge des aktiven Mandanten.

Rechte: Alle diese Ansichten stehen jedem angemeldeten Benutzer mit gewähltem Mandanten offen (Admin-Pflicht gibt es nur bei
Änderungen, siehe rechte.py); die Suche liefert nur Links zu Leseseiten und keine Preise oder Bankdaten.
Mandanten: Belege, Sendungen, Seriennummern, Bestellungen und Werkstattaufträge werden strikt auf request.mandant begrenzt.
Kontakte: Kunden und Lieferanten auch über Telefon/Mobil (Ziffernvergleich), E-Mail und Ansprechpartner.
Hilfe: zusätzlich Anleitungen aus hilfe.py (feste Texte, keine Daten); bei Fragen ganz oben, sonst hinter den Treffern."""
import re

from django.db.models import Case, Exists, F, IntegerField, OuterRef, Q, Subquery, Value, When
from django.db.models.functions import Replace
from django.http import JsonResponse
from django.urls import reverse

from apps.einkauf.models import Bestellung, Lieferantenrechnung, RechnungStatus, Wareneingang
from apps.kern import zuletzt
from apps.kern.hilfe import als_treffer as hilfe_als_treffer, hilfe_suchen, ist_frage
from apps.lager.models import Seriennummer
from apps.stammdaten.models import KENNUNGEN, Ansprechpartner, Artikel, Kunde, Lieferant
from apps.verkauf.models import Beleg, BelegUmwandlung, Versand
from apps.verkauf.views import mit_mandant
from apps.werkstatt.models import Reparatur

MIN_ZEICHEN = 2
MAX_JE_GRUPPE = 6
MAX_WOERTER = 6
MAX_LAENGE = 100
MIN_ZIFFERN = 6  # ab so vielen Ziffern gilt die Eingabe als Telefonnummer
MIN_SERIENNUMMER = 4
MIN_SENDUNGSNUMMER = 6
TRENNZEICHEN = (" ", "-", "/", "(", ")", "+", ".")
KENNUNG_NAMEN = {"ean": "EAN", "amazon_asin": "ASIN", "amazon_sku": "SKU", "amazon_fnsku": "FNSKU", "isbn": "ISBN", "upc": "UPC", "ebay_id": "eBay"}


def _filter(woerter, felder, extra=None):
    """Jedes Wort muss in mindestens einem der Felder vorkommen (Reihenfolge egal)."""
    gesamt = Q()
    for wort in woerter:
        teil = Q()
        for feld in felder:
            teil |= Q(**{feld + "__icontains": wort})
        if extra is not None:
            teil |= extra(wort)
        gesamt &= teil
    return gesamt


def _exakt_zuerst(abfrage, q, feld="nummer"):
    """Exakter Treffer der Nummer zuerst, danach nach Nummer."""
    return abfrage.annotate(_exakt=Case(When(**{feld + "__iexact": q}, then=Value(0)), default=Value(1), output_field=IntegerField())
                            ).order_by("_exakt", feld)


def _name(zeile, prefix=""):
    return " ".join(t for t in (zeile.get(prefix + "name1"), zeile.get(prefix + "name2")) if t)


def telefon_kern(q: str) -> str:
    """Die Ziffern ohne Landesvorwahl (+49/0049) und führende 0, damit „+49 221 …“ und „0221 …“ dasselbe finden.
    Leer, wenn q keine Telefonnummer ist."""
    if not re.fullmatch(r"\+?[\d\s\-/().]+", q):
        return ""
    ziffern = re.sub(r"\D", "", q)
    if len(ziffern) < MIN_ZIFFERN:
        return ""
    international = q.startswith("+") or ziffern.startswith("00")
    if international and ziffern.startswith("00"):
        ziffern = ziffern[2:]
    if international and ziffern.startswith("49"):
        ziffern = ziffern[2:]
    return ziffern.lstrip("0")


def _ziffern(feld):
    """Telefonfeld ohne Leer- und Sonderzeichen (in der Datenbank)."""
    ausdruck = F(feld)
    for zeichen in TRENNZEICHEN:
        ausdruck = Replace(ausdruck, Value(zeichen), Value(""))
    return ausdruck


def _partner_suchen(modell, verweis, q, woerter, felder):
    """Kunden bzw. Lieferanten in einer Abfrage: über die Stammfelder (wie bisher) oder über Telefon, E-Mail und
    Ansprechpartner. Direkte Treffer stehen vor den Kontakt-Treffern."""
    direkt = _filter(woerter, felder)
    ap = Ansprechpartner.objects.filter(**{verweis: OuterRef("pk")})
    ap_bedingung = _filter(woerter, ["vorname", "nachname"])
    kontakt = Q()
    abfrage = modell.objects.filter(anonymisiert=False)
    if "@" in q or (len(woerter) == 1 and len(q) >= 4):  # kurze Wörter („de“) träfen fast jede Adresse
        kontakt |= Q(email__icontains=q)
        ap_bedingung |= Q(email__icontains=q)
    if kern := telefon_kern(q):
        abfrage = abfrage.annotate(_tel=_ziffern("telefon"))
        ap = ap.annotate(_tel=_ziffern("telefon"), _mobil=_ziffern("mobil"))
        kontakt |= Q(_tel__contains=kern)
        ap_bedingung |= Q(_tel__contains=kern) | Q(_mobil__contains=kern)
    ap = ap.filter(ap_bedingung).order_by("nachname", "pk")
    abfrage = abfrage.annotate(
        _ap_vorname=Subquery(ap.values("vorname")[:1]), _ap_nachname=Subquery(ap.values("nachname")[:1]),
        _direkt=Case(When(direkt, then=Value(0)), default=Value(1), output_field=IntegerField()),
    ).filter(direkt | kontakt | Exists(ap))
    abfrage = _exakt_zuerst(abfrage, q).order_by("_exakt", "_direkt", "nummer")
    return abfrage.values("pk", "nummer", "name1", "name2", "ort", "telefon", "email", "_direkt", "_ap_vorname",
                          "_ap_nachname")[:MAX_JE_GRUPPE]


def _partner_zusatz(z, q):
    """Bei einem Kontakt-Treffer steht dabei, worüber gefunden wurde."""
    if not z["_direkt"]:
        return z["ort"]
    ap = " ".join(t for t in (z["_ap_vorname"], z["_ap_nachname"]) if t)
    if ap:
        return f"Ansprechpartner {ap}"
    if q.lower() in z["email"].lower():
        return z["email"]
    return f"Telefon {z['telefon']}" if z["telefon"] else z["ort"]


def _seriennummern(q, mandant):
    """Ziel wie in der Rückverfolgung: verkauft -> Beleg, sonst Wareneingang, sonst Artikel."""
    zeilen = Seriennummer.objects.filter(mandant=mandant, nummer__icontains=q).values(
        "nummer", "status", "artikel_id", "artikel__nummer", "position__beleg_id", "position__beleg__nummer",
        "position__beleg__mandant_id", "wareneingang_id", "wareneingang__nummer", "wareneingang__mandant_id")
    for z in _exakt_zuerst(zeilen, q)[:MAX_JE_GRUPPE]:
        if z["status"] == Seriennummer.VERKAUFT and z["position__beleg_id"] and z["position__beleg__mandant_id"] == mandant.pk:
            ziel = reverse("verkauf:beleg", args=[z["position__beleg_id"]])
            wo = f"verkauft mit {z['position__beleg__nummer'] or 'Beleg ohne Nummer'}"
        elif z["wareneingang_id"] and z["wareneingang__mandant_id"] == mandant.pk:
            ziel = reverse("einkauf:wareneingang", args=[z["wareneingang_id"]])
            wo = f"Wareneingang {z['wareneingang__nummer'] or 'ohne Nummer'}"
        else:
            ziel, wo = reverse("lager:artikel", args=[z["artikel_id"]]), "Artikel"
        yield z["nummer"], f"{z['artikel__nummer']} · {wo}", ziel


def suchen(q, mandant):
    """Liefert die Trefferliste (Liste von Wörterbüchern) für den Suchtext q."""
    q = " ".join(q.split())[:MAX_LAENGE]
    if len(q) < MIN_ZEICHEN:
        return []
    woerter = q.split(" ")[:MAX_WOERTER]
    treffer = []

    def hinzu(gruppe, titel, zusatz, url):
        treffer.append({"gruppe": gruppe, "titel": titel, "zusatz": zusatz, "url": url})

    for z in _partner_suchen(Kunde, "kunde", q, woerter, ["nummer", "name1", "name2", "name3", "ort"]):
        hinzu("Kunde", f"{z['nummer']} – {_name(z)}", _partner_zusatz(z, q), reverse("verkauf:kunde", args=[z["pk"]]))

    artikel = Artikel.objects.filter(_filter(woerter, ["nummer", "bezeichnung", "herstellernummer", *KENNUNGEN]))
    for z in _exakt_zuerst(artikel, q).values("pk", "nummer", "bezeichnung", "nicht_aktiv", *KENNUNGEN)[:MAX_JE_GRUPPE]:
        # Zusatz: die Kennung, über die der Artikel gefunden wurde (zuerst die EAN), sonst die erste vorhandene
        gefunden = [k for k in KENNUNGEN if z[k] and any(w.lower() in z[k].lower() for w in woerter)] or [k for k in KENNUNGEN if z[k]]
        zusatz = "nicht aktiv" if z["nicht_aktiv"] else (f"{KENNUNG_NAMEN[gefunden[0]]} {z[gefunden[0]]}" if gefunden else "")
        hinzu("Artikel", f"{z['nummer']} – {z['bezeichnung']}", zusatz, reverse("lager:artikel", args=[z["pk"]]))

    # Belege des aktiven Mandanten; auch die alten Nummern umgewandelter Belege (Angebot -> Bestellung -> Rechnung)
    alt = lambda wort: Exists(BelegUmwandlung.objects.filter(beleg=OuterRef("pk"), von_nummer__icontains=wort))
    belege = Beleg.objects.filter(_filter(woerter, ["nummer", "referenz", "kunde__name1"], alt), mandant=mandant, nummer__isnull=False)
    for z in _exakt_zuerst(belege, q).values("pk", "nummer", "art", "referenz", "kunde__name1", "kunde__name2",
                                             "kunde__anonymisiert")[:MAX_JE_GRUPPE]:
        art = dict(Beleg._meta.get_field("art").choices).get(z["art"], "Beleg")
        kunde = "" if z["kunde__anonymisiert"] else _name(z, "kunde__")
        referenz = z["referenz"] if any(w.lower() in z["referenz"].lower() for w in woerter) else ""
        hinzu("Beleg", z["nummer"], " · ".join(t for t in (art, kunde, referenz and f"Ref. {referenz}") if t),
              reverse("verkauf:beleg", args=[z["pk"]]))

    ohne_leer = q.replace(" ", "")
    if len(ohne_leer) >= MIN_SENDUNGSNUMMER:
        sendungen = Versand.objects.filter(beleg__mandant=mandant, sendungsnummer__icontains=ohne_leer).order_by("-pk")
        for z in sendungen.values("sendungsnummer", "beleg_id", "beleg__nummer")[:MAX_JE_GRUPPE]:
            hinzu("Sendung", z["sendungsnummer"], f"Versand zu {z['beleg__nummer'] or 'Beleg ohne Nummer'}",
                  reverse("verkauf:beleg_versand", args=[z["beleg_id"]]))

    if len(q) >= MIN_SERIENNUMMER:
        for titel, zusatz, url in _seriennummern(q, mandant):
            hinzu("Seriennummer", titel, zusatz, url)

    for z in _partner_suchen(Lieferant, "lieferant", q, woerter, ["nummer", "name1", "name2", "kurzname"]):
        hinzu("Lieferant", f"{z['nummer']} – {_name(z)}", _partner_zusatz(z, q), reverse("einkauf:lieferant", args=[z["pk"]]))

    bestellungen = Bestellung.objects.filter(_filter(woerter, ["nummer", "lieferant__name1"]), mandant=mandant)
    for z in _exakt_zuerst(bestellungen, q).values("pk", "nummer", "lieferant__name1")[:MAX_JE_GRUPPE]:
        hinzu("Bestellung", z["nummer"] or "(nicht gespeichert)", z["lieferant__name1"], reverse("einkauf:bestellung", args=[z["pk"]]))

    # Wareneingänge und Lieferantenrechnungen (Wunsch des Nutzers 20.11.2026: erfasste Rechnung war nirgends zu finden)
    eingaenge = Wareneingang.objects.filter(_filter(woerter, ["nummer", "lieferschein", "lieferant__name1", "lieferant__kurzname"]),
                                            mandant=mandant, nummer__isnull=False)
    for z in _exakt_zuerst(eingaenge, q).values("pk", "nummer", "lieferant__name1", "gebucht")[:MAX_JE_GRUPPE]:
        hinzu("Wareneingang", z["nummer"], f"{z['lieferant__name1']}{'' if z['gebucht'] else ' · nicht gebucht'}",
              reverse("einkauf:wareneingang", args=[z["pk"]]))

    rechnungen = Lieferantenrechnung.objects.filter(
        _filter(woerter, ["rechnungsnummer", "lieferant__name1", "lieferant__kurzname"],
                lambda wort: Exists(Lieferantenrechnung.wareneingaenge.through.objects.filter(
                    lieferantenrechnung=OuterRef("pk"), wareneingang__nummer__icontains=wort))), mandant=mandant)
    for z in _exakt_zuerst(rechnungen, q, "rechnungsnummer").values("pk", "rechnungsnummer", "lieferant__name1", "status")[:MAX_JE_GRUPPE]:
        status = dict(RechnungStatus.choices).get(z["status"], "")
        hinzu("Lieferantenrechnung", z["rechnungsnummer"], f"{z['lieferant__name1']} · {status}", reverse("einkauf:rechnung", args=[z["pk"]]))

    reparaturen = Reparatur.objects.filter(_filter(woerter, ["nummer", "geraet", "seriennummer", "kunde__name1"]), mandant=mandant)
    for z in _exakt_zuerst(reparaturen, q).values("pk", "nummer", "geraet", "kunde__name1", "kunde__anonymisiert")[:MAX_JE_GRUPPE]:
        kunde = "" if z["kunde__anonymisiert"] else z["kunde__name1"]
        hinzu("Werkstatt", z["nummer"], f"{z['geraet']} · {kunde}" if kunde else z["geraet"], reverse("werkstatt:detail", args=[z["pk"]]))

    # Hilfe: Anleitungen zu Fragen und Stichworten („Wie buche ich eine Kundenrechnung?“); bei einer Frage ganz oben, sonst nach den Treffern
    hilfe = [hilfe_als_treffer(e) for e in hilfe_suchen(q)]
    return hilfe + treffer if ist_frage(q) else treffer + hilfe


@mit_mandant
def schnellsuche(request):
    q = request.GET.get("q", "")
    if not q.strip():  # Palette gerade geöffnet
        return JsonResponse({"treffer": [], "frage": False, "zuletzt": zuletzt.treffer(request.user, request.mandant)})
    return JsonResponse({"treffer": suchen(q, request.mandant), "frage": ist_frage(" ".join(q.split())[:MAX_LAENGE])})
