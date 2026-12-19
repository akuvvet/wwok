"""Download-Links und Installationsanleitungen aus den Artikeln (Auftrag des Nutzers 19.12.2026).

Fester Link je Artikel (Artikel.download_link, Artikel.anleitung_link); er steht auf Bestellbestätigung, Lieferschein und
Rechnung (PDF unter den Positionen) und in der Mail dazu. Die Rechnung wird beim ersten Erzeugen eingefroren (ERechnungArchiv),
spätere Änderungen am Artikel ändern eine ausgestellte Rechnung also nicht."""
from .models import Belegart

BELEGARTEN = (Belegart.AUFTRAG, Belegart.LIEFERSCHEIN, Belegart.NACHLIEFERSCHEIN, Belegart.RECHNUNG)


def download_links(beleg, als_lieferschein=False) -> list:
    """[(Bezeichnung, Download-Link, Anleitungs-Link)] je Artikel des Belegs mit mindestens einem Link, in Positionsreihenfolge,
    jeder Artikel nur einmal (auch Unterpositionen einer Gruppe)."""
    if not beleg.pk or not (als_lieferschein or beleg.art in BELEGARTEN):
        return []
    zeilen, gesehen = [], set()
    positionen = beleg.positionen.filter(artikel__isnull=False).select_related("artikel").order_by("pos", "unterpos", "id")
    for p in positionen:
        a = p.artikel
        if a.pk in gesehen or not (a.download_link or a.anleitung_link):
            continue
        gesehen.add(a.pk)
        zeilen.append((p.bezeichnung or a.bezeichnung, a.download_link, a.anleitung_link))
    return zeilen


def download_text(beleg) -> str:
    """Block für die Mail (Platzhalter {downloads}); leer, wenn kein Artikel einen Link hat."""
    zeilen = download_links(beleg)
    if not zeilen:
        return ""
    teile = ["Downloads und Installationsanleitungen:"]
    for name, download, anleitung in zeilen:
        teile.append(f"\n{name}")
        if download:
            teile.append(f"  Download: {download}")
        if anleitung:
            teile.append(f"  Installationsanleitung: {anleitung}")
    return "\n".join(teile)


def mit_downloads(text: str, downloads: str) -> str:
    """Setzt den Download-Block vor den Gruß, wenn die Mailvorlage {downloads} nicht selbst enthält (ältere Vorlagen)."""
    if not downloads or downloads in text:
        return text
    gruss = text.rfind("Mit freundlichen Grüßen")
    if gruss < 0:
        return text.rstrip() + "\n\n" + downloads + "\n"
    return text[:gruss].rstrip() + "\n\n" + downloads + "\n\n" + text[gruss:]
