"""Gemeinsame Bausteine für die PDF-Ausdrucke (Belege, Mahnungen, Bestellungen, Werkstatt).

Seitenrahmen (Wunsch des Nutzers 02.12.2026): Firmenkopf (Logo) und Fuß stehen auf jeder Seite gleich, die Seitenzahl
lautet „Seite 1/2“. Das Logo wird deshalb nicht mehr als Inhalt der ersten Seite gesetzt, sondern bei jeder Seite gezeichnet;
der Inhalt beginnt auf allen Seiten unter dem Logo. Die Gesamtzahl der Seiten steht erst am Ende fest: `seitenzaehler`
merkt sich die Seiten und schreibt „Seite x/y“ beim Speichern.
"""
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen.canvas import Canvas

OBEN = 15 * mm  # oberer Seitenrand bis zum Logo bzw. zum Inhalt
LOGO_BREITE, LOGO_HOEHE = 60 * mm, 22 * mm


class Firmenkopf:
    """Logo des Mandanten oben rechts (höchstens 60 × 22 mm, Seitenverhältnis bleibt) auf jeder Seite.
    Ohne Logo oder bei fehlender/defekter Datei bleibt der Kopf leer, der Druck läuft weiter."""

    def __init__(self, mandant, rechts=20 * mm):
        self.rechts = rechts
        self.logo = None
        if not mandant.logo:
            return
        try:
            pfad = mandant.logo.path
            breite, hoehe = ImageReader(pfad).getSize()
            faktor = min(LOGO_BREITE / breite, LOGO_HOEHE / hoehe)
            self.logo = (pfad, breite * faktor, hoehe * faktor)
        except Exception:
            self.logo = None

    @property
    def rand_oben(self) -> float:
        """topMargin des Dokuments: Inhalt beginnt auf jeder Seite unter dem Logo."""
        return OBEN + (self.logo[2] + 3 * mm if self.logo else 0)

    def zeichnen(self, canvas):
        if not self.logo:
            return
        pfad, breite, hoehe = self.logo
        try:
            canvas.drawImage(pfad, A4[0] - self.rechts - breite, A4[1] - OBEN - hoehe, width=breite, height=hoehe,
                             mask="auto", preserveAspectRatio=True)
        except Exception:
            pass


def seitenzaehler(x, y, praefix="", schrift=("Helvetica", 7.5), ausrichtung="rechts"):
    """canvasmaker für doc.build: schreibt auf jede Seite „<praefix>Seite x/y“ an die Stelle (x, y)."""

    class SeitenCanvas(Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._seiten = []

        def showPage(self):
            self._seiten.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            gesamt = len(self._seiten)
            for zustand in self._seiten:
                self.__dict__.update(zustand)
                self.saveState()
                self.setFont(*schrift)
                self.setFillGray(0.5)
                text = f"{praefix}Seite {self._pageNumber}/{gesamt}"
                (self.drawRightString if ausrichtung == "rechts" else self.drawString)(x, y, text)
                self.restoreState()
                super().showPage()
            super().save()

    return SeitenCanvas


FOLGEZEILE = 4.2 * mm


def dokument_mit_folgekopf(puffer, firmenkopf, folgekopf, seite, unten=28 * mm, links=20 * mm, rechts=20 * mm, **meta):
    """Dokument mit eigener Folgeseite (Wunsch des Nutzers 02.12.2026, „kompakter Kopf“): ab Seite 2 stehen unter dem Logo
    die wichtigsten Belegdaten (`folgekopf`: Zeilen, die erste fett) mit Linie darunter; der Inhalt beginnt dort.
    `seite(canvas, doc)` zeichnet Fuß und Logo auf allen Seiten."""
    from reportlab.platypus import BaseDocTemplate, Frame, PageTemplate
    breite = A4[0] - links - rechts
    oben1 = firmenkopf.rand_oben
    oben2 = oben1 + len(folgekopf) * FOLGEZEILE + 4 * mm

    def folge(canvas, doc):
        seite(canvas, doc)
        canvas.saveState()
        y = A4[1] - oben1 - 3 * mm
        for i, zeile in enumerate(folgekopf):
            canvas.setFont("Helvetica-Bold" if i == 0 else "Helvetica", 8.5)
            canvas.drawString(links, y - i * FOLGEZEILE, zeile)
        canvas.setLineWidth(0.5)
        canvas.setStrokeGray(0.6)
        linie = A4[1] - oben2 + 1.5 * mm
        canvas.line(links, linie, A4[0] - rechts, linie)
        canvas.restoreState()

    doc = BaseDocTemplate(puffer, pagesize=A4, leftMargin=links, rightMargin=rechts, topMargin=oben1, bottomMargin=unten, **meta)
    doc.addPageTemplates([
        PageTemplate(id="erste", frames=[Frame(links, unten, breite, A4[1] - oben1 - unten, id="f1")], onPage=seite,
                     autoNextPageTemplate="folge"),
        PageTemplate(id="folge", frames=[Frame(links, unten, breite, A4[1] - oben2 - unten, id="f2")], onPage=folge,
                     autoNextPageTemplate="folge"),
    ])
    return doc


def seitenzahl_unten(praefix=""):
    """Seitenzahl unten rechts unter dem Fuß (A4, Rand 20 mm) – für alle Belege gleich."""
    return seitenzaehler(A4[0] - 20 * mm, 16 * mm - 3 * 3.5 * mm, praefix)
