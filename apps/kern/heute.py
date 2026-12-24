"""Seite „Heute dran“: eine Aufgabenliste je Mandant mit Sprung zur passenden Seite (Auftrag 24.12.2026).

Dieselbe Quelle speist das Dashboard (Block „Was ist zu tun“, nur Anzahlen) und den Hinweis „Ware ist da“ am Wareneingang.
Nur Lesen: nichts wird reserviert, angelegt oder gebucht (README 18: Haken „R“ nur von Hand).

Fachliche Festlegungen:
- Lieferbar = offene Kundenbestellung (Regel wie die Dashboard-Kachel, ohne aktive Proforma), deren gesamte offene Menge an
  Lagerartikeln (auch Gruppen-Komponenten) aus Bestand minus fremder Reservierung gedeckt ist und die keine P-Position hat.
  Bestellungen ohne offenen Lagerartikel (nur Leistungen/Texte) zählen nicht: sie warten auf keine Ware.
- Zu versenden: dieselbe Liste wie die Seite „Versandliste“ (apps/verkauf/versandliste.versandfaellig), dorthin führt der Link.
- Unbearbeitete Shop-Bestellung: die daraus entstandene Bestellung ist noch offen (kein Lieferschein, keine Rechnung).
- Unter Mindestbestand: dieselbe Rechnung wie der Bestellvorschlag (Bestand − Kundenbedarf + bestellt < Mindestbestand),
  hier für alle Artikel in wenigen Abfragen.
"""
from datetime import timedelta
from decimal import Decimal

from django.db.models import Count, Exists, F, OuterRef, QuerySet, Sum, Value
from django.urls import reverse
from django.utils import timezone

from apps.einkauf.models import BestellPosition, BestellStatus, Bestellung, Lieferantenrechnung, RechnungStatus
from apps.finanzen.anzahlung import status_je_proforma
from apps.finanzen.models import Bankumsatz
from apps.lager.models import Lagerbewegung, reservierende_positionen, reserviert_je_artikel
from apps.shop.models import ShopBestellung
from apps.stammdaten.models import Artikel, ArtikelMandant, Artikeltyp
from apps.verkauf.models import Beleg, Belegart, Position, Wiedervorlage, mit_offener_menge
from apps.verkauf.versandliste import versandfaellig
from apps.werkstatt.models import Reparatur, Status

from .dashboard import angebote_offen, kundenbestellungen_offen

ZEILEN = 8  # je Gruppe auf der Übersicht
ZEILEN_ALLE = 500  # „alle anzeigen“ einer Gruppe
SKONTO_TAGE = 3
NULL = Decimal("0")


# ---- Lieferbare Kundenbestellungen ----------------------------------------------------------------

def _je_artikel(abfrage, ausdruck) -> dict:
    return {z["artikel_id"]: z["s"] or NULL for z in abfrage.order_by().values("artikel_id").annotate(s=Sum(ausdruck))}


def lieferbare_bestellungen(mandant, zugang=None) -> list:
    """Offene Kundenbestellungen, die vollständig aus freiem Bestand lieferbar sind, älteste zuerst.
    zugang ({Artikel-ID: Menge}, z. B. ein Wareneingang): nur Bestellungen, die erst durch diese Menge lieferbar wurden."""
    proforma = Beleg.objects.filter(vorgaenger=OuterRef("pk"), art=Belegart.PROFORMA).exclude(folgebelege__art=Belegart.PROFORMA_STORNO)
    kandidaten = kundenbestellungen_offen(mandant).exclude(Exists(proforma))  # mit Proforma läuft die Lieferung über sie
    if zugang is not None:
        kandidaten = kandidaten.filter(Exists(Position.objects.filter(beleg=OuterRef("pk"), artikel_id__in=list(zugang))))
    bedarf, eigen, gesperrt = {}, {}, set()
    positionen = mit_offener_menge(Position.objects.filter(beleg__in=kandidaten.order_by().values("pk"))).filter(offen__gt=0)
    for p in positionen.values("beleg_id", "artikel_id", "artikel__typ", "preisliste_artikel_id", "reservieren", "gruppe__gruppe_wartet", "offen"):
        if p["artikel_id"] is None:
            if p["preisliste_artikel_id"]:  # Preislistenartikel (P): gilt in der Bestellung nur als Angebot
                gesperrt.add(p["beleg_id"])
            continue
        if p["artikel__typ"] != Artikeltyp.A:  # Leistungen und Gruppenköpfe haben keinen Lagerbestand
            continue
        je = bedarf.setdefault(p["beleg_id"], {})
        je[p["artikel_id"]] = je.get(p["artikel_id"], NULL) + p["offen"]
        if p["reservieren"] and not p["gruppe__gruppe_wartet"]:  # wie reservierende_positionen: die eigene Reservierung
            schluessel = (p["beleg_id"], p["artikel_id"])
            eigen[schluessel] = eigen.get(schluessel, NULL) + p["offen"]
    ids = {a for je in bedarf.values() for a in je}
    if not ids:
        return []
    bestand = _je_artikel(Lagerbewegung.objects.filter(mandant=mandant, artikel_id__in=ids), "menge")
    reserviert = reserviert_je_artikel(mandant, ids)

    def reicht(beleg_id, abzug):
        return all(bestand.get(a, NULL) - abzug.get(a, NULL) - (reserviert.get(a, NULL) - eigen.get((beleg_id, a), NULL)) >= menge
                   for a, menge in bedarf[beleg_id].items())

    treffer = [b for b in bedarf if b not in gesperrt and reicht(b, {}) and (zugang is None or not reicht(b, zugang))]
    return list(Beleg.objects.filter(pk__in=treffer).select_related("kunde").order_by("belegdatum", "pk"))


def durch_wareneingang_lieferbar(we) -> list:
    """„Ware ist da“: Bestellungen, die durch diesen gebuchten Wareneingang vollständig lieferbar geworden sind."""
    zugang = _je_artikel(we.positionen.all(), "menge")
    return lieferbare_bestellungen(we.mandant, zugang) if we.gebucht and zugang else []


# ---- Die Gruppen ----------------------------------------------------------------------------------
# Jede liefert (Einträge als Abfrage oder Liste, Funktion Eintrag -> Zeile).

def _zeile(titel, url, wer="", info="", betrag=None) -> dict:
    return {"titel": titel, "url": url, "wer": wer, "info": info, "betrag": betrag}


def _beleg_zeile(b, info=None) -> dict:
    return _zeile(b.nummer or f"{b.get_art_display()} (ohne Nummer)", reverse("verkauf:beleg", args=[b.pk]), b.kunde.name1,
                  info or f"vom {b.belegdatum:%d.%m.%Y}", b.summe_brutto)


def _lieferbar(mandant, heute):
    return lieferbare_bestellungen(mandant), _beleg_zeile


def _versand(mandant, heute):
    return versandfaellig(mandant), lambda b: _beleg_zeile(b, b.versandart or "Versandart fehlt")


def _skonto(mandant, heute):
    liste = (Lieferantenrechnung.objects.filter(mandant=mandant, status=RechnungStatus.OFFEN, zahlsperre=False, skonto_prozent__gt=0,
                                                skonto_bis__gte=heute, skonto_bis__lte=heute + timedelta(days=SKONTO_TAGE))
             .select_related("lieferant").prefetch_related("verrechnungen", "teilzahlungen").order_by("skonto_bis", "pk"))
    return liste, lambda r: _zeile(r.rechnungsnummer, reverse("einkauf:rechnung", args=[r.pk]), r.lieferant.name1,
                                   f"Skonto bis {r.skonto_bis:%d.%m.%Y}", r.zahlbetrag(heute))


def _proforma(mandant, heute):
    folge = Beleg.objects.filter(vorgaenger=OuterRef("pk"), art__in=(Belegart.RECHNUNG, Belegart.PROFORMA_STORNO))
    wartend = list(Beleg.objects.filter(mandant=mandant, art=Belegart.PROFORMA, abgeschlossen=True).exclude(Exists(folge))
                   .select_related("kunde").order_by("belegdatum", "pk"))
    status = status_je_proforma(wartend)
    return [b for b in wartend if status[b.pk]["code"] in ("bezahlt", "ueberzahlt")], _beleg_zeile


def _bank(mandant, heute):
    liste = Bankumsatz.objects.filter(mandant=mandant, status=Bankumsatz.OFFEN, betrag__gt=0).order_by("-buchungsdatum", "-pk")
    return liste, lambda u: _zeile(f"{u.buchungsdatum:%d.%m.%Y}", reverse("finanzen:bank"), u.name, u.zweck[:80], u.betrag)


def _lieferungen(mandant, heute):
    offen = BestellPosition.objects.filter(bestellung=OuterRef("pk"), menge__gt=F("geliefert"))
    liste = (Bestellung.objects.filter(mandant=mandant, status__in=(BestellStatus.BESTELLT, BestellStatus.TEIL), liefertermin__lt=heute)
             .filter(Exists(offen)).select_related("lieferant").order_by("liefertermin", "pk"))
    return liste, lambda b: _zeile(b.nummer_text, reverse("einkauf:bestellung", args=[b.pk]), b.lieferant.name1,
                                   f"Liefertermin {b.liefertermin:%d.%m.%Y}")


def unter_mindestbestand(mandant) -> list:
    """Artikel mit festem Mindestbestand, bei denen Bestand − Kundenbedarf + bestellt darunter liegt (wie der Bestellvorschlag)."""
    fest = dict(ArtikelMandant.objects.filter(mandant=mandant, mindestbestand__gt=0, artikel__typ__in=(Artikeltyp.A, Artikeltyp.P),
                                              artikel__nicht_aktiv=False).values_list("artikel_id", "mindestbestand"))
    if not fest:
        return []
    ids = list(fest)
    lager = _je_artikel(Lagerbewegung.objects.filter(mandant=mandant, artikel_id__in=ids), "menge")
    kunden = _je_artikel(mit_offener_menge(reservierende_positionen(mandant, mit_wartenden=True).filter(artikel_id__in=ids))
                         .filter(offen__gt=0), "offen")
    bestellt = _je_artikel(BestellPosition.objects.filter(
        bestellung__mandant=mandant, artikel_id__in=ids,
        bestellung__status__in=(BestellStatus.ENTWURF, BestellStatus.BESTELLT, BestellStatus.TEIL)), F("menge") - F("geliefert"))
    unter = [a for a, ziel in fest.items() if lager.get(a, NULL) - kunden.get(a, NULL) + bestellt.get(a, NULL) < ziel]
    zeilen = []
    for artikel in Artikel.objects.filter(pk__in=unter).order_by("nummer"):
        artikel.lager, artikel.mindestbestand = lager.get(artikel.pk, NULL), fest[artikel.pk]
        zeilen.append(artikel)
    return zeilen


def _mindestbestand(mandant, heute):
    return unter_mindestbestand(mandant), lambda a: _zeile(a.nummer, reverse("lager:artikel", args=[a.pk]), a.bezeichnung,
                                                           f"Bestand {a.lager.normalize():f}, Mindestbestand {Decimal(a.mindestbestand).normalize():f}")


def _wiedervorlagen(mandant, heute):
    liste = (Wiedervorlage.objects.filter(mandant=mandant, erledigt=False, faellig__lte=heute)
             .select_related("kunde").order_by("faellig", "pk"))
    return liste, lambda w: _zeile(w.text, reverse("verkauf:beleg", args=[w.beleg_id]) if w.beleg_id
                                   else reverse("verkauf:kunde", args=[w.kunde_id]), w.kunde.name1, f"fällig {w.faellig:%d.%m.%Y}")


def _mahnungen(mandant, heute):
    from apps.finanzen.services import mahnvorschlag
    # mahnvorschlag legt beim ersten Aufruf die Standard-Mahnstufen an: nur, wenn es überhaupt Rechnungen gibt
    hat_offene = Beleg.objects.filter(mandant=mandant, art=Belegart.RECHNUNG, abgeschlossen=True).exists()
    return (mahnvorschlag(mandant, heute) if hat_offene else []), lambda z: _zeile(
        z["beleg"].nummer, reverse("finanzen:beleg", args=[z["beleg"].pk]), z["beleg"].kunde.name1, z["stufe"].bezeichnung, z["offen"])


def _reparaturen(mandant, heute):
    liste = (Reparatur.objects.filter(mandant=mandant).exclude(status__in=(Status.ABGEHOLT, Status.STORNIERT))
             .select_related("kunde").order_by("angenommen_am", "pk"))
    return liste, lambda r: _zeile(r.nummer, reverse("werkstatt:detail", args=[r.pk]), r.kunde.name1,
                                   f"{r.get_status_display()} · {r.geraet}")


def _angebote(mandant, heute):
    return angebote_offen(mandant, heute).select_related("kunde").order_by("-belegdatum", "-pk"), _beleg_zeile


def _shop(mandant, heute):
    liste = (ShopBestellung.objects.filter(shop__mandant=mandant, beleg__in=kundenbestellungen_offen(mandant).order_by().values("pk"))
             .select_related("beleg__kunde", "shop").order_by("importiert_am", "pk"))

    def zeile(s):
        info = f"{s.shop.name} {s.bestellnummer}" + (" · im Shop storniert" if s.im_shop_storniert_am else "")
        return _beleg_zeile(s.beleg, info)
    return liste, zeile


# (Schlüssel, Titel, Einträge, Seite dazu, Beschriftung des Links dorthin)
GRUPPEN = (
    ("lieferbar", "Lieferbare Kundenbestellungen", _lieferbar, ("verkauf:belege", "?art=AB&status=dashboard"), "Offene Bestellungen"),
    ("versand", "Zu versenden", _versand, ("verkauf:versandliste", ""), "Versandliste"),
    ("skonto", f"Skonto läuft ab (in {SKONTO_TAGE} Tagen)", _skonto, ("einkauf:rechnungen", ""), "Lieferantenrechnungen"),
    ("proforma", "Bezahlte Proformas: in Rechnung umwandeln", _proforma, ("finanzen:offene_posten", ""), "Offene Posten"),
    ("bank", "Offene Bankumsätze (Eingänge)", _bank, ("finanzen:bank", ""), "Zahlungen Kunden"),
    ("lieferungen", "Überfällige Lieferungen", _lieferungen, ("einkauf:bestellungen", "?status=bestellt"), "Bestellungen"),
    ("mindestbestand", "Unter Mindestbestand", _mindestbestand, ("einkauf:vorschlag", ""), "Bestellvorschlag"),
    ("wiedervorlagen", "Fällige Wiedervorlagen", _wiedervorlagen, ("verkauf:start", ""), "Verkauf"),
    ("mahnungen", "Mahnfällige Rechnungen", _mahnungen, ("finanzen:mahnwesen", ""), "Mahnwesen"),
    ("reparaturen", "Offene Reparaturen", _reparaturen, ("werkstatt:liste", ""), "Reparaturen"),
    ("angebote", "Offene Angebote", _angebote, ("verkauf:belege", "?art=AN&status=dashboard"), "Angebote"),
    ("shop", "Unbearbeitete Shop-Bestellungen", _shop, ("shop:uebersicht", ""), "Shop & Online"),
)


def _anzahlen(abfragen) -> dict:
    """{Schlüssel: Anzahl} für mehrere Abfragen in EINER Datenbankabfrage (UNION), damit das Dashboard schlank bleibt."""
    if not abfragen:
        return {}
    teile = [q.order_by().annotate(gruppe=Value(k)).values("gruppe").annotate(n=Count("pk")).values_list("gruppe", "n")
             for k, q in abfragen.items()]
    return dict(teile[0].union(*teile[1:], all=True))


def gruppen(mandant, heute=None, grenze=ZEILEN, nur=None) -> list:
    """Nicht leere Gruppen mit Anzahl und höchstens `grenze` Zeilen (0 = nur zählen, für das Dashboard); nur = eine Gruppe."""
    heute = heute or timezone.localdate()
    geladen = {g[0]: g[2](mandant, heute) for g in GRUPPEN if not nur or g[0] == nur}
    gezaehlt = _anzahlen({k: e for k, (e, _) in geladen.items() if isinstance(e, QuerySet)})
    ergebnis = []
    for schluessel, titel, _, (ziel, parameter), ziel_text in GRUPPEN:
        if schluessel not in geladen:
            continue
        eintraege, zeile = geladen[schluessel]
        anzahl = gezaehlt.get(schluessel, 0) if isinstance(eintraege, QuerySet) else len(eintraege)
        if anzahl:
            ergebnis.append({"schluessel": schluessel, "titel": titel, "anzahl": anzahl,
                             "zeilen": [zeile(e) for e in eintraege[:grenze]] if grenze else [],
                             "mehr": bool(grenze) and anzahl > grenze, "url": reverse(ziel) + parameter, "url_text": ziel_text})
    return ergebnis


def uebersicht(mandant, heute=None) -> dict:
    """Für das Dashboard: nur die Anzahlen und ihre Summe."""
    liste = gruppen(mandant, heute, grenze=0)
    return {"gruppen": liste, "gesamt": sum(g["anzahl"] for g in liste)}
