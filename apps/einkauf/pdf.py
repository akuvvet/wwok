"""Lieferantenbestellung als PDF."""
from decimal import ROUND_HALF_UP, Decimal
from io import BytesIO

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from apps.kern.pdfhilfe import Firmenkopf, dokument_mit_folgekopf, seitenzahl_unten
from reportlab.platypus import KeepTogether, Paragraph, Spacer, Table, TableStyle

from apps.stammdaten.models import Steuersatz
from apps.verkauf.pdf import absatz, euro, zahl


def steuer_aufteilung(bestellung) -> list:
    """[(Prozent, Steuer)] je Steuersatz (Wunsch des Nutzers 26.11.2026: Netto, USt und Endsumme wie in Mention).
    Steuersatz des Artikels; Positionen nur aus der Preisliste bekommen den Standardsatz (wie beim Anlegen im Wareneingang)."""
    standard = Steuersatz.standard()
    netto = {}
    for p in bestellung.positionen.select_related("artikel__steuersatz"):
        prozent = p.artikel.steuersatz.prozent if p.artikel_id else (standard.prozent if standard else Decimal("0"))
        netto[prozent] = netto.get(prozent, Decimal("0")) + p.netto
    return [(pr, (n * pr / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)) for pr, n in sorted(netto.items(), reverse=True)]


def bestellung_pdf(bestellung) -> bytes:
    m, lf = bestellung.mandant, bestellung.lieferant
    basis = getSampleStyleSheet()["Normal"]
    normal = ParagraphStyle("n", parent=basis, fontName="Helvetica", fontSize=9, leading=12)
    klein = ParagraphStyle("k", parent=normal, fontSize=7.5, leading=10, textColor=colors.grey)
    titel = ParagraphStyle("t", parent=normal, fontName="Helvetica-Bold", fontSize=14, leading=18)
    fett = ParagraphStyle("f", parent=normal, fontName="Helvetica-Bold")

    firmenkopf = Firmenkopf(m)

    def seite(canvas, doc):
        canvas.saveState()
        firmenkopf.zeichnen(canvas)
        canvas.setFont("Helvetica", 7.5)
        canvas.setFillColor(colors.grey)
        canvas.drawCentredString(A4[0] / 2, 16 * mm, f"{m.firmenname} · {m.strasse} · {m.plz} {m.ort} · {m.telefon} · {m.email}")
        canvas.restoreState()

    kundennr = next((d.unsere_kundennummer for d in lf.mandantendaten.all() if d.mandant_id == m.pk), "")
    folgekopf = [f"Bestellung {bestellung.nummer} · Datum {bestellung.datum:%d.%m.%Y}"
                 + (f" · Unsere Kundennr. {kundennr}" if kundennr else ""), lf.name1]  # Folgeseiten (02.12.2026)
    puffer = BytesIO()
    doc = dokument_mit_folgekopf(puffer, firmenkopf, folgekopf, seite, title=bestellung.nummer, author=m.firmenname)
    ap = bestellung.ansprechpartner
    z_hd = ("z. Hd. " + " ".join(t for t in (str(ap.anrede) if ap.anrede_id else "", ap.vorname, ap.nachname) if t)) if ap else ""
    anschrift = "\n".join(t for t in (lf.name1, lf.name2, z_hd, lf.strasse, f"{lf.plz} {lf.ort}") if t)
    daten = [["Bestellnummer", bestellung.nummer], ["Datum", bestellung.datum.strftime("%d.%m.%Y")]]
    if lf.nummer:
        daten.append(["Lieferanten-Nr.", lf.nummer])
    if kundennr:
        daten.append(["Unsere Kundennr.", kundennr])
    if bestellung.bezugnahme:
        daten.append(["Bezugnahme", bestellung.bezugnahme])
    if bestellung.liefertermin:
        daten.append(["Liefertermin", bestellung.liefertermin.strftime("%d.%m.%Y")])
    if bestellung.versandart:
        daten.append(["Versandart", bestellung.versandart])
    rechts = Table([[absatz(a, klein), absatz(b, normal)] for a, b in daten], colWidths=[30 * mm, 40 * mm])
    kopf = Table([[absatz(anschrift, normal), rechts]], colWidths=[100 * mm, 70 * mm])
    kopf.setStyle(TableStyle([("VALIGN", (0, 0), (-1, -1), "TOP")]))
    inhalt = [absatz(f"{m.firmenname} · {m.strasse} · {m.plz} {m.ort}", klein), Spacer(1, 4 * mm), kopf, Spacer(1, 10 * mm),
              Paragraph(f"Bestellung {bestellung.nummer}", titel), Spacer(1, 4 * mm)]
    zeilen = [[absatz(t, fett) for t in ("Pos.", "Best.-Nr.", "Bezeichnung", "Menge", "Preis netto", "Gesamt netto")]]
    for i, p in enumerate(bestellung.positionen.select_related("artikel"), start=1):
        zeilen.append([str(i), absatz(p.bestellnummer or p.nummer, normal), absatz(p.bezeichnung, normal),
                       zahl(p.menge), euro(p.ek), euro(p.netto)])
    t = Table(zeilen, colWidths=[12 * mm, 26 * mm, 66 * mm, 16 * mm, 24 * mm, 26 * mm], repeatRows=1)
    t.setStyle(TableStyle([("FONT", (0, 1), (-1, -1), "Helvetica", 9), ("VALIGN", (0, 0), (-1, -1), "TOP"),
                           ("ALIGN", (3, 0), (-1, -1), "RIGHT"), ("LINEBELOW", (0, 0), (-1, 0), 0.8, colors.black),
                           ("LINEBELOW", (0, 1), (-1, -1), 0.25, colors.lightgrey)]))
    summen = [["Summe netto", euro(bestellung.summe_netto)]]
    steuern = steuer_aufteilung(bestellung)
    for prozent, steuer in steuern:
        summen.append([f"Umsatzsteuer {zahl(prozent)} %", euro(steuer)])
    summen.append(["Endsumme", euro(bestellung.summe_netto + sum((s for _, s in steuern), Decimal("0")))])
    st = Table(summen, colWidths=[40 * mm, 30 * mm], hAlign="RIGHT")
    st.setStyle(TableStyle([("ALIGN", (1, 0), (1, -1), "RIGHT"), ("FONT", (0, 0), (-1, -1), "Helvetica", 9),
                            ("FONT", (0, -1), (-1, -1), "Helvetica-Bold", 10),
                            ("LINEABOVE", (0, -1), (-1, -1), 0.8, colors.black)]))
    inhalt += [t, Spacer(1, 4 * mm), KeepTogether([st])]  # Summenblock nie auf zwei Seiten
    if bestellung.bemerkung:
        inhalt += [Spacer(1, 4 * mm), absatz(bestellung.bemerkung, normal)]
    doc.build(inhalt, canvasmaker=seitenzahl_unten(f"Bestellung {bestellung.nummer} · "))
    return puffer.getvalue()
