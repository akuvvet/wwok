"""Bankabgleich für Abbuchungen: Zahlungen an Lieferanten aus dem Kontoauszug (Entscheidung des Nutzers 11.12.2026).

Automatisch gebucht wird nur das Eindeutige:
- die Rechnungsnummer einer offenen oder exportierten Lieferantenrechnung steht im Verwendungszweck und der Betrag ist genau
  ihr Zahlbetrag (voll, mit Skonto oder der exportierte Teilbetrag); bei mehreren Nummern die Summe ihrer Zahlbeträge,
- die Abbuchung ist die Summe eines SEPA-Exports (Sammelüberweisung, `Zahlungslauf`).
Vorschlag (bleibt offen, Buchen mit einem Klick): Rechnungsnummer im Text bei anderem Betrag, oder Empfänger passt zum
Lieferanten und der Betrag genau zu einer seiner offenen Rechnungen. Alles andere bleibt wie bisher „ignoriert“.
"""
import re
from datetime import timedelta
from functools import lru_cache
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from apps.einkauf import services as einkauf
from apps.einkauf.models import Lieferantenrechnung, RechnungStatus, Zahlungslauf

from .models import Bankumsatz

LAUF_TAGE_VOR, LAUF_TAGE_NACH = 3, 10  # so weit darf die Abbuchung vom Ausführungsdatum des SEPA-Exports abweichen
NACHBUCHEN_TAGE = 60  # so alte Abbuchungen prüft der Import erneut (Rechnung wurde erst nach der Abbuchung erfasst)
AUSWAHL_MAX = 30
SKONTO_KULANZ_TAGE = 5  # so lange nach Ablauf der Skontofrist gilt der Skontobetrag noch als volle Zahlung (Laufzeit der Bank)
IBAN_IM_TEXT = re.compile(r"\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){2,7}(?: ?[A-Z0-9]{1,4})?\b")
RECHTSFORMEN = {"GMBH", "AG", "KG", "CO", "MBH", "UG", "EK", "OHG", "GBR", "SE", "LTD", "BV", "INC", "SARL", "SRL", "UND", "EV"}


class Abgleich:
    """Offene Rechnungen und Zahlungsläufe eines Mandanten, für einen Import oder eine Seite nur einmal geladen."""

    def __init__(self, mandant):
        self.mandant = mandant
        self._rechnungen = self._laeufe = None

    @property
    def rechnungen(self) -> list:
        if self._rechnungen is None:
            self._rechnungen = list(Lieferantenrechnung.objects
                                    .filter(mandant=self.mandant, status__in=(RechnungStatus.OFFEN, RechnungStatus.EXPORTIERT))
                                    .select_related("lieferant").prefetch_related("verrechnungen", "teilzahlungen").order_by("faellig", "id"))
        return self._rechnungen

    @property
    def laeufe(self) -> list:
        """Noch nicht abgebuchte SEPA-Exporte, die vollständig sind: jeder Posten ist noch exportiert und die Summe stimmt."""
        if self._laeufe is None:
            self._laeufe = []
            for lauf in Zahlungslauf.objects.filter(mandant=self.mandant, bankumsatz__isnull=True).prefetch_related("posten__rechnung__lieferant"):
                posten = list(lauf.posten.all())
                if (posten and sum((p.betrag for p in posten), Decimal("0")) == lauf.summe
                        and all(p.rechnung.status == RechnungStatus.EXPORTIERT for p in posten)):
                    self._laeufe.append(lauf)
        return self._laeufe

    def neu_laden(self):
        self._rechnungen = self._laeufe = None


@lru_cache(maxsize=4096)
def _muster(nummer: str):
    """Rechnungsnummer als Suchmuster. Wo die Nummer selbst ein Trennzeichen hat oder zwischen Buchstaben und Ziffern wechselt,
    dürfen im Auszug bis zu zwei Trennzeichen stehen oder fehlen (RE-2026/4711 = RE2026 4711); innerhalb einer Ziffern- oder
    Buchstabenfolge höchstens ein Leerzeichen (Zeilenumbruch des Auszugs). Davor und danach keine weitere Ziffer bzw. kein
    weiterer Buchstabe, auch nicht hinter Binde- oder Schrägstrich: 12345 steckt nicht in 512345, 123456-7 oder 10.01.2026."""
    roh = (nummer or "").upper()
    zeichen = [(c, i) for i, c in enumerate(roh) if c.isalnum()]
    if len(zeichen) < 4:
        return None
    teile = [re.escape(zeichen[0][0])]
    for (a, i), (b, j) in zip(zeichen, zeichen[1:]):
        gleiche_folge = j == i + 1 and a.isdigit() == b.isdigit()
        teile.append((" ?" if gleiche_folge else r"[\W_]{0,2}") + re.escape(b))
    vor = r"(?<![0-9])(?<![0-9][-/])" if zeichen[0][0].isdigit() else "(?<![A-Z0-9])"
    nach = r"(?![-/]?[0-9])" if zeichen[-1][0].isdigit() else "(?![A-Z0-9])"
    return re.compile(vor + "".join(teile) + nach)


def nummer_im_text(nummer: str, text: str) -> bool:
    muster = _muster(nummer)
    # IBANs im Text sind keine Rechnungsnummern (lange Ziffernfolgen, in denen fast jede kurze Nummer steckt)
    return bool(muster and muster.search(IBAN_IM_TEXT.sub(" ", (text or "").upper())))


def _schwach(nummer: str) -> bool:
    """Kurze reine Zahlen (z. B. 2026) stehen zufällig in vielen Texten: sie zählen nur zusammen mit Lieferant oder Betrag."""
    zeichen = [c for c in (nummer or "") if c.isalnum()]
    return len(zeichen) < 6 and all(c.isdigit() for c in zeichen)


def _worte(text: str) -> list:
    return [w for w in re.findall(r"[A-Z0-9ÄÖÜ]+", (text or "").upper()) if w not in RECHTSFORMEN]


def name_passt(lieferant, umsatz) -> bool:
    """Empfänger der Abbuchung ist dieser Lieferant: gleiche IBAN oder gleicher Name (Banken kürzen Namen ab)."""
    iban = (lieferant.iban or "").replace(" ", "").upper()
    if iban and iban == (umsatz.iban or "").replace(" ", "").upper():
        return True
    bank = _worte(umsatz.name)
    if not bank:
        return False
    b = " ".join(bank)
    for name in (lieferant.name1, lieferant.kurzname, lieferant.kontoinhaber):
        worte = _worte(name)
        if not worte:
            continue
        n = " ".join(worte)
        if len(n) >= 4 and (b == n or b.startswith(n + " ") or n.startswith(b + " ") or (len(b) >= 8 and n.startswith(b))):
            return True
        if len(worte[0]) >= 5 and worte[0] == bank[0]:
            return True
    return False


def _mit_skonto(rechnung, datum):
    """Zahlbetrag mit Skonto, solange die Abbuchung höchstens SKONTO_KULANZ_TAGE nach der Skontofrist liegt (die Bank bucht
    die fristgerecht beauftragte Überweisung später); danach gilt der Betrag ohne Skonto."""
    if rechnung.skonto_prozent and rechnung.skonto_bis and datum <= rechnung.skonto_bis + timedelta(days=SKONTO_KULANZ_TAGE):
        return rechnung.zahlbetrag(rechnung.skonto_bis)
    return rechnung.zahlbetrag(datum)


def volle_betraege(rechnung, datum) -> set:
    """Beträge, mit denen die Rechnung ganz bezahlt ist: mit Skonto (bis kurz nach Ablauf der Frist) und ohne Skonto."""
    return {w for w in (rechnung.zahlbetrag(datum), rechnung.offener_betrag, _mit_skonto(rechnung, datum)) if w > 0}


def _von_hand_angezahlt(rechnung) -> bool:
    """Teilzahlung im Einkauf von Hand gebucht (ohne Abbuchung): Die Abbuchung dazu kann dieselbe Zahlung sein – nie von
    selbst buchen, sonst zählte sie doppelt und die Rechnung stünde zu Unrecht auf bezahlt."""
    return any(not t.storniert and t.bankumsatz_id is None for t in rechnung.teilzahlungen.all())


def _nicht_von_selbst(rechnung) -> bool:
    return rechnung.zahlsperre or _von_hand_angezahlt(rechnung)


def _passt_genau(rechnung, betrag, datum) -> bool:
    return betrag in volle_betraege(rechnung, datum) or (rechnung.sepa_betrag is not None and rechnung.sepa_betrag == betrag)


def _teil(rechnung, betrag, datum) -> bool:
    """Teilzahlung statt „bezahlt“: kleiner als der Zahlbetrag und keiner der vollen Beträge."""
    return betrag < rechnung.zahlbetrag(datum) and betrag not in volle_betraege(rechnung, datum)


def pruefen(umsatz, abgleich=None) -> dict:
    """Was zu einer Abbuchung passt: {"sicher": [(Rechnung, Betrag, Teilzahlung)] oder None, "lauf": Zahlungslauf oder None,
    "vorschlag": [Rechnung], "laeufe": [Zahlungslauf]} – sicher/lauf wird automatisch gebucht, der Rest ist Vorschlag."""
    ergebnis = {"sicher": None, "lauf": None, "vorschlag": [], "laeufe": []}
    if umsatz.betrag >= 0:
        return ergebnis
    abgleich = abgleich or Abgleich(umsatz.mandant)
    betrag, datum = -umsatz.betrag, umsatz.buchungsdatum
    text = f"{umsatz.zweck} {umsatz.referenz}"
    mit_nr = [r for r in abgleich.rechnungen if nummer_im_text(r.rechnungsnummer, text)]
    stark = [r for r in mit_nr if not _schwach(r.rechnungsnummer) or name_passt(r.lieferant, umsatz)]
    genau = [r for r in mit_nr if _passt_genau(r, betrag, datum)]
    if len(genau) > 1 and any(name_passt(r.lieferant, umsatz) for r in genau):  # gleiche Nummer bei zwei Lieferanten
        genau = [r for r in genau if name_passt(r.lieferant, umsatz)]
    # automatisch nur: genau eine Rechnung, keine Zahlsperre, keine von Hand gebuchte Anzahlung; eine kurze reine Zahl als
    # Rechnungsnummer (steht zufällig in vielen Texten) nur, wenn auch der Empfänger der Lieferant ist
    if len(genau) == 1 and genau[0] in stark and not _nicht_von_selbst(genau[0]):
        ergebnis["sicher"] = [(genau[0], betrag, _teil(genau[0], betrag, datum))]
        return ergebnis
    if len(stark) >= 2 and not any(_nicht_von_selbst(r) for r in stark):  # eine Überweisung für mehrere Rechnungen
        for je in (lambda r: r.zahlbetrag(datum), lambda r: _mit_skonto(r, datum), lambda r: r.offener_betrag):
            if sum((je(r) for r in stark), Decimal("0")) == betrag and all(je(r) > 0 for r in stark):
                ergebnis["sicher"] = [(r, je(r), False) for r in stark]
                return ergebnis
    # Sammelüberweisung: Summe eines SEPA-Exports
    laeufe = [lauf for lauf in abgleich.laeufe if lauf.summe == betrag]
    mit_referenz = [lauf for lauf in laeufe if lauf.referenz and lauf.referenz.upper() in text.upper()]
    nah = mit_referenz or [lauf for lauf in laeufe
                           if lauf.ausfuehrung - timedelta(days=LAUF_TAGE_VOR) <= datum <= lauf.ausfuehrung + timedelta(days=LAUF_TAGE_NACH)]
    saetze = {frozenset(p.rechnung_id for p in lauf.posten.all()) for lauf in nah}
    if len(saetze) == 1:  # derselbe Export zweimal erzeugt zählt als einer: der neueste
        ergebnis["lauf"] = max(nah, key=lambda lauf: lauf.pk)
        return ergebnis
    ergebnis["laeufe"] = sorted(laeufe, key=lambda lauf: -lauf.pk)
    vorschlag = list(stark) + [r for r in genau if r not in stark]
    for r in abgleich.rechnungen:  # ohne Rechnungsnummer: Empfänger ist der Lieferant und der Betrag passt genau
        if r not in vorschlag and _passt_genau(r, betrag, datum) and name_passt(r.lieferant, umsatz):
            vorschlag.append(r)
    ergebnis["vorschlag"] = vorschlag
    return ergebnis


def _belegt(umsatz) -> bool:
    return (umsatz.status == Bankumsatz.ZUGEORDNET or umsatz.lieferantenrechnungen.exists()
            or umsatz.lieferantenteilzahlungen.filter(storniert=False).exists()
            or umsatz.zahlungen.filter(storno_zu__isnull=True, storniert_durch__isnull=True).exists()
            or umsatz.gutschrift_zahlungen.filter(storniert=False).exists())


@transaction.atomic
def buchen(umsatz, teile, benutzer=None, lauf=None) -> list:
    """Bucht die Abbuchung auf Lieferantenrechnungen: [(Rechnung, Betrag, Teilzahlung)]. Alles oder nichts."""
    umsatz = Bankumsatz.objects.select_for_update().get(pk=umsatz.pk)
    if umsatz.betrag >= 0:
        raise ValueError("Nur eine Abbuchung lässt sich als Lieferantenzahlung buchen.")
    if _belegt(umsatz):
        raise ValueError("Umsatz ist bereits zugeordnet.")
    if not teile:
        raise ValueError("Bitte eine Lieferantenrechnung angeben.")
    if any(r.mandant_id != umsatz.mandant_id for r, _, _ in teile):
        raise ValueError("Die Rechnung gehört zu einem anderen Mandanten.")
    datum = min(umsatz.buchungsdatum, timezone.localdate())  # vordatierte Buchung der Bank: nicht in der Zukunft buchen
    for rechnung, betrag, teil in teile:
        if teil:
            einkauf.teilzahlung_buchen(rechnung, betrag, datum, benutzer, bankumsatz=umsatz)
        else:
            einkauf.rechnung_bezahlt_buchen(rechnung, betrag, datum, benutzer, bankumsatz=umsatz)
    if lauf is not None:
        Zahlungslauf.objects.filter(pk=lauf.pk).update(bankumsatz=umsatz)
    umsatz.status = Bankumsatz.ZUGEORDNET
    umsatz.save(update_fields=["status"])
    return teile


@transaction.atomic
def lauf_buchen(umsatz, lauf, benutzer=None) -> list:
    """Sammelabbuchung: jede Rechnung des SEPA-Exports mit ihrem überwiesenen Betrag (voll oder Teilbetrag). Der Export wird
    gesperrt und neu gelesen: er gilt nur einmal und nur, solange alle seine Rechnungen noch „exportiert“ sind."""
    lauf = Zahlungslauf.objects.select_for_update().get(pk=lauf.pk)
    if lauf.mandant_id != umsatz.mandant_id or lauf.bankumsatz_id:
        raise ValueError("Dieser SEPA-Export ist schon einer Abbuchung zugeordnet.")
    posten = list(lauf.posten.select_related("rechnung"))
    if not posten or sum((p.betrag for p in posten), Decimal("0")) != lauf.summe or lauf.summe != -umsatz.betrag:
        raise ValueError("Die Summe des SEPA-Exports passt nicht zur Abbuchung.")
    for p in posten:
        if p.rechnung.status != RechnungStatus.EXPORTIERT or (p.teilbetrag and p.rechnung.sepa_betrag != p.betrag):
            raise ValueError(f"Die Rechnung {p.rechnung.rechnungsnummer} aus diesem SEPA-Export ist inzwischen anders gebucht – "
                             "bitte die Rechnungen einzeln zuordnen.")
    return buchen(umsatz, [(p.rechnung, p.betrag, p.teilbetrag) for p in posten], benutzer, lauf=lauf)


def rechnung_buchen(umsatz, rechnung, benutzer=None) -> list:
    """Von Hand aus dem Bankabgleich: ganzer Betrag der Abbuchung auf eine Rechnung, als Teilzahlung, wenn er kleiner ist."""
    betrag = -umsatz.betrag
    return buchen(umsatz, [(rechnung, betrag, _teil(rechnung, betrag, umsatz.buchungsdatum))], benutzer)


def automatisch(umsatz, benutzer=None, abgleich=None):
    """„gebucht“, „vorschlag“ (bleibt offen zur Prüfung) oder None (keine Lieferantenrechnung passt)."""
    abgleich = abgleich or Abgleich(umsatz.mandant)
    treffer = pruefen(umsatz, abgleich)
    if not umsatz.ohne_automatik and (treffer["sicher"] or treffer["lauf"]):
        try:
            with transaction.atomic():
                if treffer["sicher"]:
                    buchen(umsatz, treffer["sicher"], benutzer)
                else:
                    lauf_buchen(umsatz, treffer["lauf"], benutzer)
        except ValueError:  # z. B. Rechnung gerade von Hand bezahlt: bleibt offen zur Prüfung
            return "vorschlag"
        abgleich.neu_laden()
        umsatz.refresh_from_db()
        return "gebucht"
    if treffer["sicher"] or treffer["lauf"] or treffer["vorschlag"] or treffer["laeufe"]:
        return "vorschlag"
    return None


def nachbuchen(mandant, benutzer=None, abgleich=None, ohne=(), auch_offene=False) -> int:
    """Ältere Abbuchungen erneut prüfen: die Rechnung wurde oft erst nach der Abbuchung erfasst (Lastschrift des Lieferanten).
    Eindeutige werden gebucht; passt jetzt ein Vorschlag, wird eine ignorierte Abbuchung wieder offen. Von Hand ignorierte
    und solche mit stornierter Zahlung bleiben unberührt."""
    abgleich = abgleich or Abgleich(mandant)
    if not abgleich.rechnungen:
        return 0
    status = (Bankumsatz.IGNORIERT, Bankumsatz.OFFEN) if auch_offene else (Bankumsatz.IGNORIERT,)
    umsaetze = (Bankumsatz.objects.filter(mandant=mandant, betrag__lt=0, status__in=status, ohne_automatik=False, vorschlag__isnull=True,
                                          buchungsdatum__gte=timezone.localdate() - timedelta(days=NACHBUCHEN_TAGE))
                .exclude(pk__in=ohne).order_by("buchungsdatum", "id"))
    anzahl = 0
    for umsatz in umsaetze:
        ergebnis = automatisch(umsatz, benutzer, abgleich)
        if ergebnis == "gebucht":
            anzahl += 1
        elif ergebnis == "vorschlag" and umsatz.status == Bankumsatz.IGNORIERT:
            Bankumsatz.objects.filter(pk=umsatz.pk, status=Bankumsatz.IGNORIERT).update(status=Bankumsatz.OFFEN)
    return anzahl


def auswahl(umsatz, abgleich) -> list:
    """Für die Bankseite: [(Wert, Text, vorgeschlagen)] – erst passende SEPA-Exporte und Vorschläge, dann die übrigen offenen
    Rechnungen, die dem Betrag am nächsten liegen."""
    treffer = pruefen(umsatz, abgleich)
    betrag = -umsatz.betrag
    vorgeschlagen = list(treffer["vorschlag"]) + [r for r, _, _ in (treffer["sicher"] or []) if r not in treffer["vorschlag"]]
    zeilen = []
    for lauf in ([treffer["lauf"]] if treffer["lauf"] else []) + treffer["laeufe"]:
        zeilen.append((f"lauf:{lauf.pk}", f"SEPA-Export vom {lauf.ausfuehrung:%d.%m.%Y} · {len(lauf.posten.all())} Rechnung(en) · "
                                          f"{_euro(lauf.summe)}", True))
    rest = sorted((r for r in abgleich.rechnungen if r not in vorgeschlagen),
                  key=lambda r: abs(r.zahlbetrag(umsatz.buchungsdatum) - betrag))[:max(AUSWAHL_MAX - len(vorgeschlagen), 0)]
    for r in vorgeschlagen + rest:
        zeilen.append((f"re:{r.pk}", f"{r.lieferant.kurz} · {r.rechnungsnummer} · offen {_euro(r.zahlbetrag(umsatz.buchungsdatum))}",
                       r in vorgeschlagen))
    return zeilen


def _euro(betrag) -> str:
    return f"{betrag:.2f} €".replace(".", ",")


def zuordnung(umsatz) -> list:
    """Für die Anzeige eines zugeordneten Umsatzes: [(Rechnung, Betrag, Teilzahlung)]."""
    zeilen = [(r, r.bezahlter_betrag, False) for r in umsatz.lieferantenrechnungen.all()]
    zeilen += [(t.rechnung, t.betrag, True) for t in umsatz.lieferantenteilzahlungen.all() if not t.storniert]
    return zeilen

