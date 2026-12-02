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


def seitenzahl_unten(praefix=""):
    """Seitenzahl unten rechts unter dem Fuß (A4, Rand 20 mm) – für alle Belege gleich."""
    return seitenzaehler(A4[0] - 20 * mm, 16 * mm - 3 * 3.5 * mm, praefix)
