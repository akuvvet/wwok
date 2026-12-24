"""Hochgeladene Lieferantenrechnungen (mehrere Dateien auf einmal, Wunsch des Inhabers 24.12.2026): E-Rechnungen werden wie bisher
übernommen, alles andere wird zum vorbelegten Erfassungsformular – gebucht wird erst, wenn der Benutzer speichert.

Je Datei entsteht eine Ergebniszeile, sie liegt in der Sitzung (nur eigener Mandant). Die Datei zum Prüfen liegt solange in der
Zwischenablage (nicht öffentlich, wird nach dem Speichern bzw. nach einem Tag gelöscht); an der Lieferantenrechnung selbst gibt es
keinen Ablageort für Originale."""
import io
from datetime import date
from decimal import Decimal
from urllib.parse import urlparse

from django.db import transaction

from apps.kern.models import Mandant
from apps.stammdaten.models import Lieferant

from . import ablage, erechnung, pdf_erkennung, services
from .models import BestellStatus, Bestellung, Lieferantenrechnung

ORDNER = "rechnungseingang"
SCHLUESSEL = "rechnung_dateien"  # in der Sitzung
MAX_DATEIEN = 20
MAX_BYTES = 10 * 1024 * 1024
MAX_SEITEN = 15
MAX_ZEILEN = 40


def ust_normal(text):
    """USt-ID zum Vergleichen: ohne Leerzeichen und Punkte, groß."""
    return "".join(c for c in (text or "") if c.isalnum()).upper()


def pdf_text(inhalt: bytes) -> str:
    try:
        from pypdf import PdfReader
        seiten = PdfReader(io.BytesIO(inhalt)).pages
        return "\n".join(s.extract_text() or "" for s in seiten[:MAX_SEITEN])
    except Exception as fehler:  # kaputt oder mit Kennwort
        raise erechnung.ERechnungFehler(f"PDF nicht lesbar: {fehler}")


def _domain(adresse: str) -> str:
    adresse = (adresse or "").strip().lower()
    if "@" in adresse:
        return adresse.rsplit("@", 1)[1]
    host = urlparse(adresse if "//" in adresse else "//" + adresse).hostname or ""
    return host.removeprefix("www.")


def lieferanten_daten() -> list:
    ergebnis = []
    for lf in Lieferant.objects.filter(gesperrt=False):
        adressen = [lf.email, lf.webseite, *lf.email_weitere.replace(",", " ").split()]
        ergebnis.append(pdf_erkennung.LieferantDaten(pk=lf.pk, name=lf.name1, ust_id=lf.ust_id, iban=lf.iban,
                                                     domains=tuple({d for d in map(_domain, adressen) if "." in d})))
    return ergebnis


def eigene_daten() -> pdf_erkennung.EigeneDaten:
    mandanten = list(Mandant.objects.all())
    return pdf_erkennung.EigeneDaten(
        ust_ids=tuple(m.ust_id for m in mandanten), ibans=tuple(m.iban for m in mandanten),
        namen=tuple(m.firmenname for m in mandanten),
        domains=tuple(d for m in mandanten for d in map(_domain, (m.email, m.internet, m.absender_email)) if d))


def dublette(mandant, lieferant_id, nummer):
    if not lieferant_id or not nummer:
        return None
    return Lieferantenrechnung.objects.filter(mandant=mandant, lieferant_id=lieferant_id, rechnungsnummer__iexact=nummer).first()


def verknuepfung(mandant, lieferant, text: str):
    """(freie Wareneingänge, offene Bestellungen ohne passenden Wareneingang), deren Nummer bzw. Lieferschein im Text steht."""
    wareneingaenge, bestellt = [], set()
    for we in services.freie_wareneingaenge(mandant, lieferant).prefetch_related("positionen__bestellposition__bestellung")[:200]:
        nummern = {p.bestellposition.bestellung.nummer for p in we.positionen.all() if p.bestellposition_id}
        if we.bestellung_id:
            nummern.add(we.bestellung.nummer)
        if any(pdf_erkennung.kommt_vor(text, k) for k in [we.nummer, we.lieferschein, *nummern]):
            wareneingaenge.append(we)
            bestellt |= nummern
    offene = Bestellung.objects.filter(mandant=mandant, lieferant=lieferant, vorlaeufig=False,
                                       status__in=[BestellStatus.ENTWURF, BestellStatus.BESTELLT, BestellStatus.TEIL])
    return wareneingaenge, [b for b in offene if b.nummer not in bestellt and pdf_erkennung.kommt_vor(text, b.nummer)]


def _text(wert) -> str:
    if wert is None:
        return ""
    if isinstance(wert, Decimal):
        return f"{wert:.2f}".replace(".", ",")
    return wert.isoformat() if isinstance(wert, date) else str(wert)


def _zum_pruefen(mandant, zeile, inhalt, dateiname, werte, lieferant, text=""):
    """Zeile um die vorbelegten Werte ergänzen und die Datei zum Ansehen zwischenlagern."""
    name = dateiname[-80:]
    token = ablage.speichern(inhalt, name, ORDNER)
    felder = {f: _text(werte.get(f)) for f in ("rechnungsnummer", "datum", "netto", "steuer", "brutto", "faellig", "skonto_prozent",
                                               "skonto_bis", "betrag_fremd")}
    zeile.update(status="pruefen", id=token.split("__")[0], token=token, werte=felder, waehrung=werte.get("waehrung") or "EUR",
                 lieferant=lieferant.pk if lieferant else None, lieferant_name=lieferant.name1 if lieferant else "",
                 nummer=felder["rechnungsnummer"], brutto=felder["brutto"], wareneingaenge=[], bestellungen=[])
    if lieferant:
        wareneingaenge, bestellungen = verknuepfung(mandant, lieferant, text)
        zeile["wareneingaenge"] = [str(w.pk) for w in wareneingaenge]
        zeile["bestellungen"] = [[b.pk, b.nummer] for b in bestellungen]
    if doppelt := dublette(mandant, zeile["lieferant"], zeile["nummer"]):
        zeile["doppelt"] = doppelt.pk
    return zeile


def lieferant_zur_erechnung(daten):
    """Lieferant zu den Angaben einer E-Rechnung: USt-ID, Name, Namensanfang nur bei genau einem Treffer."""
    lieferant = Lieferant.objects.filter(ust_id__iexact=daten["ust_id"]).first() if daten["ust_id"] else None
    if lieferant is None and daten["lieferant"]:
        lieferant = Lieferant.objects.filter(name1__iexact=daten["lieferant"]).first()
    if lieferant is None and daten["lieferant"]:  # sonst wird nicht geraten
        treffer = list(Lieferant.objects.filter(name1__icontains=daten["lieferant"][:20])[:2])
        lieferant = treffer[0] if len(treffer) == 1 else None
    return lieferant


def _erechnung(mandant, zeile, inhalt, dateiname, daten):
    ust_mandant, ust_empfaenger = ust_normal(mandant.ust_id), ust_normal(daten["empfaenger_ust_id"])
    if ust_mandant and ust_empfaenger and ust_mandant != ust_empfaenger:
        raise ValueError(f"Die Rechnung ist an eine andere USt-ID gerichtet ({daten['empfaenger_ust_id']}"
                         f"{', ' + daten['empfaenger'] if daten['empfaenger'] else ''}) als die des Mandanten – nicht übernommen.")
    lieferant = lieferant_zur_erechnung(daten)
    if lieferant is None:
        zeile = _zum_pruefen(mandant, zeile, inhalt, dateiname, {**daten, "rechnungsnummer": daten["nummer"]}, None)
        zeile.update(quelle="e-rechnung",
                     meldung=f"Lieferant nicht erkannt – bitte wählen (Lieferant „{daten['lieferant']}“ nicht gefunden).")
        return zeile
    ust_lieferant = ust_normal(lieferant.ust_id)
    if daten["ust_id"] and ust_lieferant and ust_normal(daten["ust_id"]) != ust_lieferant:
        raise ValueError(f"Die USt-ID in der Rechnung ({daten['ust_id']}) passt nicht zu Lieferant {lieferant.name1} "
                         f"({lieferant.ust_id}) – nicht übernommen.")
    with transaction.atomic():
        r = services.rechnung_erfassen(mandant, lieferant, daten["nummer"], daten["datum"], daten["netto"],
                                       daten["brutto"], daten["steuer"], quelle="e-rechnung")
        if daten["faellig"]:
            r.faellig = daten["faellig"]
            r.save()
    zeile.update(status="erfasst", rechnung=r.pk, lieferant=lieferant.pk, lieferant_name=lieferant.name1, nummer=r.rechnungsnummer,
                 brutto=_text(r.brutto), meldung=f"E-Rechnung {r.rechnungsnummer} von {lieferant.name1} übernommen.")
    return zeile


def _pdf_ohne_xml(mandant, zeile, inhalt, dateiname, lieferanten, eigene):
    text = pdf_text(inhalt)
    werte = pdf_erkennung.erkenne(text, lieferanten, eigene)
    lieferant = Lieferant.objects.filter(pk=werte["lieferant"]).first() if werte["lieferant"] else None
    zeile = _zum_pruefen(mandant, zeile, inhalt, dateiname, werte, lieferant, text)
    hinweise = list(werte["hinweise"])
    fremde = {ust_normal(u) for u in eigene.ust_ids if u} - {ust_normal(mandant.ust_id)}
    kompakt = ust_normal(text)
    if mandant.ust_id and ust_normal(mandant.ust_id) not in kompakt and any(u in kompakt for u in fremde):
        hinweise.append(f"Im Text steht die USt-ID eines anderen Mandanten – bitte prüfen, ob die Rechnung an {mandant.kurzname} geht.")
    meldung = "Bitte prüfen und speichern." if lieferant else "Lieferant nicht erkannt – bitte wählen."
    zeile.update(quelle="pdf", merkmal=werte["lieferant_merkmal"], hinweise=hinweise, meldung=meldung)
    return zeile


def verarbeiten(mandant, dateien) -> list:
    """Je Datei eine Ergebniszeile; ein Fehler bricht die anderen nicht ab."""
    if len(dateien) > MAX_DATEIEN:
        raise ValueError(f"Höchstens {MAX_DATEIEN} Dateien auf einmal.")
    lieferanten, eigene = lieferanten_daten(), eigene_daten()
    ergebnis = []
    for datei in dateien:
        zeile = {"datei": datei.name[-150:]}
        try:
            if datei.size > MAX_BYTES:
                raise ValueError(f"Die Datei ist größer als {MAX_BYTES // (1024 * 1024)} MB.")
            endung = datei.name.lower().rsplit(".", 1)[-1]
            if endung not in ("pdf", "xml"):
                raise ValueError("Nur PDF- oder XML-Dateien.")
            inhalt = datei.read()
            try:
                daten = erechnung.lese(datei.name, inhalt)
            except erechnung.KeinXml:
                zeile = _pdf_ohne_xml(mandant, zeile, inhalt, datei.name, lieferanten, eigene)
            else:
                zeile = _erechnung(mandant, zeile, inhalt, datei.name, daten)
        except (ValueError, ArithmeticError, erechnung.ERechnungFehler) as fehler:
            zeile.update(status="fehler", meldung=str(fehler))
        ergebnis.append(zeile)
    return ergebnis


# ---- Ergebniszeilen in der Sitzung -----------------------------------------------------------------

def zeilen(session, mandant) -> list:
    stand = session.get(SCHLUESSEL) or {}
    return stand.get("zeilen", []) if stand.get("mandant") == mandant.pk else []


def merken(session, mandant, neu) -> None:
    """Die neuen Zeilen; noch nicht geprüfte aus früheren Läufen bleiben darunter stehen."""
    offen = [z for z in zeilen(session, mandant) if z["status"] == "pruefen"]
    session[SCHLUESSEL] = {"mandant": mandant.pk, "zeilen": (neu + offen)[:MAX_ZEILEN]}


def zeile_holen(session, mandant, zeilen_id):
    """Noch zu prüfende Zeile dieses Mandanten oder None."""
    return next((z for z in zeilen(session, mandant) if z.get("id") == zeilen_id and z["status"] == "pruefen"), None) \
        if zeilen_id else None


def erledigt(session, mandant, zeile, rechnung) -> int:
    """Nach dem Speichern: Zeile abhaken, zwischengelagerte Datei löschen. Rückgabe: noch zu prüfende Zeilen."""
    ablage.loeschen(zeile["token"], ORDNER)
    alle = zeilen(session, mandant)
    for z in alle:
        if z.get("id") == zeile["id"]:
            z.update(status="erfasst", rechnung=rechnung.pk, lieferant_name=rechnung.lieferant.name1, nummer=rechnung.rechnungsnummer,
                     brutto=_text(rechnung.brutto), meldung="Gespeichert.", hinweise=[])
    session[SCHLUESSEL] = {"mandant": mandant.pk, "zeilen": alle}
    return sum(1 for z in alle if z["status"] == "pruefen")


def formular(mandant, zeile) -> tuple:
    """(Vorbelegung des Erfassungsformulars, Angaben für die Anzeige „erkannt“/„nicht erkannt“)."""
    lieferant = Lieferant.objects.filter(pk=zeile["lieferant"]).first() if zeile["lieferant"] else None
    entwurf = dict(zeile["werte"], waehrung=zeile["waehrung"], wareneingaenge=zeile["wareneingaenge"])
    if lieferant:
        entwurf.update(lieferant=lieferant.pk, lieferant_text=f"{lieferant.kurz} – {lieferant.name1} ({lieferant.nummer})")
    erkannt = {f: bool(v) for f, v in zeile["werte"].items()}
    erkannt["lieferant"] = lieferant is not None
    doppelt = dublette(mandant, zeile["lieferant"], zeile["nummer"])
    return entwurf, {**zeile, "erkannt": erkannt, "doppelt": doppelt}
