"""Belegdruck als PDF (DIN A4, Positionen, Summen, Zahlungstext, Firmendaten im Fuß)."""
from decimal import Decimal
from io import BytesIO
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from apps.kern.pdfhilfe import Firmenkopf, dokument_mit_folgekopf, seitenzahl_unten
from reportlab.platypus import KeepTogether, Paragraph, Spacer, Table, TableStyle

from .models import Belegart


def euro(wert) -> str:
    return f"{wert:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + " €"


def zahl(wert) -> str:
    return f"{wert.normalize():f}".replace(".", ",")


def absatz(text, stil):
    return Paragraph(escape(text or "").replace("\n", "<br/>"), stil)


def positionstext(text, keys, stil, spalte_mm):
    """Positionstext mit Lizenzschlüsseln (Vorgabe des Nutzers 02.12.2026): jeder Key in einer eigenen Zeile, nie umbrochen.
    Lange Keys werden so weit verkleinert, dass sie in die Spalte passen (abzüglich Innenrand). Schrift Helvetica: sie ist
    eingebettet (apps/kern/pdfa.py), Courier wäre es nicht und machte die E-Rechnung zu einem ungültigen PDF/A."""
    markup = escape(text or "").replace("\n", "<br/>")
    if keys:
        platz = spalte_mm * mm - 14  # Innenrand der Tabelle (je 6 pt) und etwas Luft
        markup += "<br/>Lizenzschlüssel:"
        for key in keys:
            groesse = min(8.0, platz / max(stringWidth(key, "Helvetica", 1), 1))
            markup += f'<br/><font size="{groesse:.2f}">{escape(key)}</font>'
    return Paragraph(markup, stil)


def downloadblock(beleg, als_lieferschein, normal, fett) -> list:
    """Download-Links und Installationsanleitungen der Artikel (apps/verkauf/downloads.py). Eine Adresse wird nie umbrochen,
    sondern bei Bedarf kleiner gesetzt, damit sie als Ganzes kopierbar bleibt (wie die Lizenzschlüssel)."""
    from .downloads import download_links
    zeilen = download_links(beleg, als_lieferschein)
    if not zeilen:
        return []
    platz = 170 * mm - 4
    teile = [absatz("Downloads und Installationsanleitungen:", fett)]
    for name, download, anleitung in zeilen:
        markup = escape(name)
        for bezeichnung, adresse in (("Download", download), ("Installationsanleitung", anleitung)):
            if adresse:
                vorne = f"{bezeichnung}: "
                groesse = min(9.0, platz / max(stringWidth(vorne + adresse, "Helvetica", 1), 1))
                markup += f'<br/><font size="{groesse:.2f}">{escape(vorne + adresse)}</font>'
        teile.append(Paragraph(markup, normal))
    return [Spacer(1, 3 * mm), KeepTogether(teile[:2])] + teile[2:] + [Spacer(1, 3 * mm)]


def anzahlungen(beleg) -> list:
    """Auf die Rechnung verrechnete Anzahlungen: [(Quelle, Betrag, Datum der letzten Zahlung)]."""
    if beleg.art != Belegart.RECHNUNG or not beleg.pk:
        return []
    from django.db.models import Max, Sum
    zeilen = []
    # nur beim Abschluss verrechnete Anzahlungen: der ausgestellte Beleg ändert sich später nicht (GoBD)
    for z in beleg.anzahlungen.filter(bei_abschluss=True, storno_zu__isnull=True).order_by().values("quelle").annotate(s=Sum("betrag")):
        if z["s"]:
            quelle = beleg.__class__.objects.get(pk=z["quelle"])
            zeilen.append((quelle, z["s"], quelle.zahlungen.filter(betrag__gt=0).aggregate(d=Max("datum"))["d"]))
    # Aus einer Bestellung umgewandelt: ihre Anzahlungen hängen direkt an der Rechnung (Stand bei der Umwandlung, GoBD)
    from apps.finanzen.services import anzahlung_bei_umwandlung
    summe, datum, umwandlung = anzahlung_bei_umwandlung(beleg)
    if summe:
        from types import SimpleNamespace
        frueher = SimpleNamespace(get_art_display=lambda: Belegart(umwandlung.von_art).label, nummer=umwandlung.von_nummer)
        zeilen.append((frueher, summe, datum))
    return zeilen


def beleg_pdf(beleg, als_lieferschein=False) -> bytes:
    """als_lieferschein: Lieferschein zur Rechnung (ohne Preise und Summen), z. B. nach Vorkasse; bucht nichts."""
    m = beleg.mandant
    basis = getSampleStyleSheet()["Normal"]
    normal = ParagraphStyle("n", parent=basis, fontName="Helvetica", fontSize=9, leading=12)
    klein = ParagraphStyle("k", parent=normal, fontSize=7.5, leading=10, textColor=colors.grey)
    titel = ParagraphStyle("t", parent=normal, fontName="Helvetica-Bold", fontSize=14, leading=18)
    fett = ParagraphStyle("f", parent=normal, fontName="Helvetica-Bold")
    entwurf = not beleg.nummer or (beleg.art in (Belegart.RECHNUNG, Belegart.GUTSCHRIFT) and not beleg.abgeschlossen)
    ueberschrift = f"Lieferschein zur Rechnung {beleg.nummer or ''}".strip() if als_lieferschein else \
        f"{beleg.get_art_display()} {beleg.nummer or ''}".strip()

    firmenkopf = Firmenkopf(m)

    def seite(canvas, doc):
        canvas.saveState()
        firmenkopf.zeichnen(canvas)
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.grey)
        zeilen = [
            f"{m.firmenname} · {m.strasse} · {m.plz} {m.ort}",
            " · ".join(t for t in (f"USt-ID {m.ust_id}" if m.ust_id else "",
                                   f"Steuernr. {m.steuernummer}" if m.steuernummer else "",
                                   f"IBAN {m.iban}" if m.iban else "", f"BIC {m.bic}" if m.bic else "") if t),
            " · ".join(t for t in (m.telefon, m.email) if t),
        ]
        for i, zeile in enumerate(zeilen):
            canvas.drawCentredString(A4[0] / 2, 16 * mm - i * 3.5 * mm, zeile)
        if entwurf:
            canvas.setFont("Helvetica-Bold", 60)
            canvas.setFillColor(colors.Color(0.85, 0.85, 0.85, alpha=0.5))
            canvas.translate(A4[0] / 2, A4[1] / 2)
            canvas.rotate(45)
            canvas.drawCentredString(0, 0, "ENTWURF")
        canvas.restoreState()

    k = beleg.kunde
    # Folgeseiten: kompakter Kopf statt Anschrift und Datenblock (Wunsch des Nutzers 02.12.2026)
    folgekopf = [f"{ueberschrift} · Kunden-Nr. {k.nummer} · Datum {beleg.belegdatum:%d.%m.%Y}",
                 " · ".join(t for t in (k.name1, f"Ansprechpartner: {beleg.ansprechpartner}" if beleg.ansprechpartner else "") if t)]
    puffer = BytesIO()
    doc = dokument_mit_folgekopf(puffer, firmenkopf, folgekopf, seite, title=str(beleg), author=m.firmenname)
    seitenzahl = seitenzahl_unten(f"{ueberschrift} · ")  # „Rechnung RE2026-… · Seite 2/3“
    inhalt = [absatz(f"{m.firmenname} · {m.strasse} · {m.plz} {m.ort}", klein), Spacer(1, 4 * mm)]

    anschrift = beleg.rechnungsanschrift or "\n".join(
        t for t in (k.name1, k.name2, k.strasse, f"{k.plz} {k.ort}") if t)
    daten = [["Kunden-Nr.", k.nummer], ["Datum", beleg.belegdatum.strftime("%d.%m.%Y")]]
    if beleg.art == Belegart.RECHNUNG:
        ld = beleg.lieferdatum
        daten.append(["Lieferdatum", ld.strftime("%d.%m.%Y") if ld else "siehe Positionen"])
    if beleg.nummer:
        daten.insert(0, ["Bestell-Nr." if beleg.art == Belegart.AUFTRAG else f"{beleg.get_art_display()}-Nr.", beleg.nummer])
    if beleg.referenz and not beleg.bezugnahme:  # mit Bezugnahmetext steht die Referenz im Satz über den Positionen
        daten.append(["Ihre Referenz", beleg.referenz + (f" vom {beleg.referenz_vom:%d.%m.%Y}" if beleg.referenz_vom else "")])
    if beleg.ansprechpartner:
        daten.append(["Ansprechpartner", str(beleg.ansprechpartner)])
    if beleg.bearbeiter:
        daten.append(["Bearbeiter", beleg.bearbeiter.get_full_name() or beleg.bearbeiter.get_username()])
    if beleg.art == Belegart.ANGEBOT and beleg.gueltig_bis:
        daten.append(["Gültig bis", beleg.gueltig_bis.strftime("%d.%m.%Y")])
    if beleg.liefertermin:
        daten.append(["Liefertermin", beleg.liefertermin.strftime("%d.%m.%Y")])
    if beleg.bezug_text:  # Vorgänger, sonst die letzte frühere Nummer eines umgewandelten Belegs
        daten.append(["Bezug", beleg.bezug_text])
    rechte_spalte = Table([[absatz(a, klein), absatz(b, normal)] for a, b in daten], colWidths=[28 * mm, 40 * mm])
    kopf = Table([[absatz(anschrift, normal), rechte_spalte]], colWidths=[100 * mm, 70 * mm])
    kopf.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    inhalt += [kopf, Spacer(1, 10 * mm),
               Paragraph(escape(ueberschrift), titel), Spacer(1, 4 * mm)]

    if beleg.vortext:
        inhalt += [absatz(beleg.vortext, normal), Spacer(1, 4 * mm)]
    if beleg.bezugnahme_satz:  # „Ihre telefonische Bestellung 4711 vom 01.12.2026“ direkt über dem Positionskopf
        inhalt += [absatz(beleg.bezugnahme_satz, normal), Spacer(1, 2 * mm)]
    # Lieferscheine zeigen nur Position, Artikel, Bezeichnung und Menge – keine Preise, keine Summen (Hinweis des Nutzers 03.12.2026)
    ohne_preise = als_lieferschein or beleg.art in (Belegart.LIEFERSCHEIN, Belegart.NACHLIEFERSCHEIN)
    spalten = ("Pos.", "Artikel", "Bezeichnung", "Menge") if ohne_preise else (
        "Pos.", "Artikel", "Bezeichnung", "Menge", "Preis", "Rabatt", "Netto")
    zeilen = [[absatz(t, fett) for t in spalten]]
    from apps.esd.versand import keys_im_pdf_zurueckhalten  # esd baut auf verkauf auf, daher erst hier
    keys_zurueck = bool(beleg.pk) and keys_im_pdf_zurueckhalten(beleg)
    for p in beleg.positionen.select_related("artikel", "preisliste_artikel"):
        text = p.bezeichnung + (f"\n{p.zusatztext}" if p.zusatztext else "")
        if p.lieferschein_id and not p.gruppe_id:
            text += f"\nLieferschein {p.lieferschein.nummer} vom {p.lieferschein.belegdatum:%d.%m.%Y}"
        if not als_lieferschein and not p.gruppe_id and beleg.art not in (
                Belegart.LIEFERSCHEIN, Belegart.NACHLIEFERSCHEIN, Belegart.GUTSCHRIFT, Belegart.PROFORMA_STORNO):
            grundpreis = p.grundpreis_text  # brutto je Stück nach Rabatt (Preisangabenverordnung)
            if grundpreis:
                text += f"\nGrundpreis: {grundpreis}"
        seriennummern = [sn.nummer for sn in p.seriennummern.all()] or (
            [sn.nummer for sn in p.quellposition.seriennummern.all()] if p.quellposition_id else [])
        if seriennummern:
            text += "\nSeriennummer(n): " + ", ".join(seriennummern)
        keys = [v.key.key for v in p.esd_vergaben.filter(status="aktiv").order_by("id").select_related("key")] or (
            [v.key.key for v in p.quellposition.esd_vergaben.filter(status="aktiv").order_by("id").select_related("key")]
            if p.quellposition_id else [])
        if keys and keys_zurueck:  # Vorkasse, noch nicht bezahlt: Keys erst nach dem Zahlungseingang
            keys, text = [], text + "\nLizenzschlüssel folgen nach Zahlungseingang."
        spalte_mm = 117 if ohne_preise else 55
        if p.gruppe_id:  # Unterartikel einer Gruppe: eingerückt, ohne Einzelpreise
            zeilen.append(["", absatz(p.artikelnummer, normal), positionstext("   – " + text, keys, normal, spalte_mm),
                           zahl(p.menge), "", "", ""][:len(spalten)])
            continue
        if ohne_preise:
            zeilen.append([str(p.pos), absatz(p.artikelnummer, normal), positionstext(text, keys, normal, spalte_mm), zahl(p.menge)])
            continue
        zeilen.append([str(p.pos), absatz(p.artikelnummer, normal), positionstext(text, keys, normal, spalte_mm),
                       zahl(p.menge), euro(p.einzelpreis) + (f"\nje {p.preiseinheit} Stück" if p.preiseinheit > 1 else ""),
                       f"{zahl(p.rabatt_prozent)} %" if p.rabatt_prozent else "",
                       euro(p.netto_gesamt)])
    breiten = [12 * mm, 24 * mm, 117 * mm, 17 * mm] if ohne_preise else [12 * mm, 24 * mm, 55 * mm, 17 * mm, 24 * mm, 16 * mm, 22 * mm]
    tabelle = Table(zeilen, colWidths=breiten, repeatRows=1)
    tabelle.setStyle(TableStyle([
        ("FONT", (0, 1), (-1, -1), "Helvetica", 9), ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("ALIGN", (3, 0), (-1, -1), "RIGHT"), ("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.black),
        ("LINEBELOW", (0, 1), (-1, -1), 0.25, colors.lightgrey)]))
    inhalt += [tabelle, Spacer(1, 4 * mm)]
    if beleg.art == Belegart.AUFTRAG and beleg.pk:  # Teilübernahme: die Positionen zeigen nur den Rest, das Übernommene steht hier
        from .uebernahme import pdf_zeilen
        bereits = pdf_zeilen(beleg)
        if bereits:
            inhalt += [KeepTogether([absatz("Bereits geliefert/berechnet:", fett)] + [absatz(z, normal) for z in bereits]), Spacer(1, 4 * mm)]
    if als_lieferschein:
        if beleg.versandanschrift and beleg.versandanschrift != beleg.rechnungsanschrift:
            inhalt += [absatz("Lieferanschrift:", fett), absatz(beleg.versandanschrift, normal), Spacer(1, 3 * mm)]
        if beleg.versandart:
            inhalt += [absatz(f"Versandart: {beleg.versandart}", normal)]
        inhalt += downloadblock(beleg, True, normal, fett)
        doc.build(inhalt, canvasmaker=seitenzahl)
        return puffer.getvalue()

    vorab = [] if ohne_preise else anzahlungen(beleg)
    if not ohne_preise:
        inhalt += _summenblock(beleg, vorab)
    if beleg.versandanschrift and beleg.versandanschrift != beleg.rechnungsanschrift:
        inhalt += [absatz("Lieferanschrift:", fett), absatz(beleg.versandanschrift, normal), Spacer(1, 3 * mm)]
    if beleg.versandart:
        inhalt += [absatz(f"Versandart: {beleg.versandart}", normal)]
    for hinweis in beleg.steuerhinweise():  # ohne MwSt (EG-Ausland, Drittland): Pflichthinweis nach § 14a UStG
        inhalt += [absatz(hinweis, fett)]
    if beleg.art == Belegart.GUTSCHRIFT and beleg.gutschrift_grund:  # freie Gutschrift: der Grund gehört auf den Beleg
        inhalt += [Spacer(1, 3 * mm), absatz(f"Grund der Gutschrift: {beleg.gutschrift_grund}", normal)]
    for quelle, betrag, datum in vorab:
        inhalt += [Spacer(1, 3 * mm), absatz(
            f"Betrag dankend erhalten{f' am {datum:%d.%m.%Y}' if datum else ''}: {euro(betrag)} "
            f"({quelle.get_art_display()} {quelle.nummer}).", fett)]
    if beleg.art == Belegart.PROFORMA:
        inhalt += [Spacer(1, 3 * mm), absatz(f"Bitte geben Sie bei der Zahlung als Verwendungszweck die Nummer {beleg.nummer} an.", fett)]
    if beleg.art == Belegart.PROFORMA_STORNO:
        inhalt += [Spacer(1, 3 * mm), absatz("Die Proforma-Rechnung ist storniert. Dieser Beleg ist keine Rechnung und keine Gutschrift "
                                             "im Sinne des Umsatzsteuergesetzes.", fett)]
    if beleg.art == Belegart.PROFORMA:
        inhalt += [Spacer(1, 3 * mm), absatz("Diese Proforma-Rechnung ist keine Rechnung im Sinne des Umsatzsteuergesetzes. "
                                             "Sie dient der Vorabinformation bzw. der Zahlung im Voraus; die Rechnung folgt mit der Lieferung.", fett)]
    if beleg.zahlungstext and beleg.art not in (Belegart.LIEFERSCHEIN, Belegart.PROFORMA_STORNO):
        inhalt += [Spacer(1, 3 * mm), absatz(beleg.zahlungstext, normal)]
    inhalt += downloadblock(beleg, False, normal, fett)
    if beleg.schlusstext:
        inhalt += [Spacer(1, 3 * mm), absatz(beleg.schlusstext, normal)]
    doc.build(inhalt, canvasmaker=seitenzahl)
    return puffer.getvalue()


def _summenblock(beleg, vorab):
    """Belegrabatt, Nebenkosten, Summe netto, Umsatzsteuer, Gesamtbetrag und Anzahlungen – nicht auf Lieferscheinen."""
    summen = []
    if beleg.rabatt_prozent:
        roh = {}
        for p in beleg.positionen.all():
            roh[p.steuer_prozent] = roh.get(p.steuer_prozent, Decimal("0")) + p.netto_gesamt
        _, rabatte = beleg.nach_rabatt(roh)
        summen.append([f"Positionen netto", euro(sum(roh.values(), Decimal("0")))])
        summen.append([f"Belegrabatt {zahl(beleg.rabatt_prozent)} %", "-" + euro(sum(rabatte.values(), Decimal("0")))])
    for name, wert in (("Versandkosten netto", beleg.versandkosten), ("Verpackung netto", beleg.verpackung),
                       ("Versicherung netto", beleg.versicherung)):
        if wert:
            summen.append([name, euro(wert)])
    summen += [["Summe netto", euro(beleg.summe_netto)], ["Umsatzsteuer", euro(beleg.summe_steuer)],
               ["Gutschriftbetrag" if beleg.art == Belegart.GUTSCHRIFT else "Gesamtbetrag", euro(beleg.summe_brutto)]]
    if vorab:
        erhalten = sum((b for _, b, _ in vorab), Decimal("0"))
        summen.append(["abzüglich erhaltene Zahlung", "-" + euro(erhalten)])
        summen.append(["Restbetrag", euro(beleg.summe_brutto - erhalten)])
    st = Table(summen, colWidths=[40 * mm, 30 * mm], hAlign="RIGHT")
    st.setStyle(TableStyle([("ALIGN", (1, 0), (1, -1), "RIGHT"), ("FONT", (0, 0), (-1, -1), "Helvetica", 9),
                            ("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 10),
                            ("LINEABOVE", (0, -1), (-1, -1), 0.8, colors.black)]))
    return [KeepTogether([st]), Spacer(1, 6 * mm)]  # Summe netto, Umsatzsteuer, Gesamtbetrag nie auf zwei Seiten
