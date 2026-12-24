"""Zellen für CSV-Exporte: deutsche Schreibweise und Schutz davor, dass Excel Eingaben als Formel ausführt."""
from decimal import Decimal


def csv_text(wert) -> str:
    if wert is None:
        return ""
    if isinstance(wert, Decimal):
        return f"{wert:.2f}".replace(".", ",")
    if isinstance(wert, int):
        return str(wert)  # auch negative Zahlen bleiben Zahlen
    if hasattr(wert, "strftime"):
        return wert.strftime("%d.%m.%Y")
    text = str(wert)
    return "'" + text if text.startswith(("=", "+", "-", "@")) else text  # Excel würde sonst eine Formel ausführen
