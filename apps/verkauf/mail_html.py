"""
Gestaltete Fassung jeder ausgehenden Mail (Wunsch des Nutzers 15.12.2026): Text, Unterschrift des Benutzers, Logo des
Mandanten und Firmenfuß (Anschrift, Kontakt, Inhaber, Steuer, Bank, Datenschutz). Alle Angaben kommen aus
Verwaltung → Mandanten; leere Angaben entfallen. Der reine Text bleibt als zweite Fassung in der Mail.
"""
import mimetypes
from email.mime.image import MIMEImage

from django.utils.html import escape, format_html, urlize
from django.utils.safestring import mark_safe

from apps.kern.layout import STANDARD_AKZENT, gueltig

GRUSSZEILE = "mit freundlichen grüßen"
SCHRIFT = "font-family:Arial,Helvetica,sans-serif"


def benutzername(benutzer) -> str:
    """Unterschrift: „A. Kuvvet“ aus Vor- und Nachname (Verwaltung → Benutzer). Ohne hinterlegten Namen leer –
    dann unterschreibt die Firma, kein Anmeldename."""
    if benutzer is None or not getattr(benutzer, "is_authenticated", False):
        return ""
    vor, nach = (benutzer.first_name or "").strip(), (benutzer.last_name or "").strip()
    if vor and nach:
        return f"{vor[0].upper()}. {nach}"
    return nach or vor


def kontakt_email(mandant, benutzer) -> str:
    """Die eigene Adresse des Benutzers, wenn sie zur Mail-Domain des Mandanten gehört, sonst die Adresse des Mandanten."""
    basis = mandant.email or mandant.absender_email
    eigene = (getattr(benutzer, "email", "") or "").strip() if benutzer is not None else ""
    if eigene and basis and eigene.rsplit("@", 1)[-1].lower() == basis.rsplit("@", 1)[-1].lower():
        return eigene
    return basis


def fusszeilen(mandant, benutzer) -> list:
    """Blöcke des Firmenfußes als Listen von (Bezeichnung, Wert, Link); leere Werte entfallen."""
    m = mandant
    anschrift = " - ".join(t for t in (m.strasse, f"{m.plz} {m.ort}".strip()) if t)
    email = kontakt_email(m, benutzer)
    internet = (m.internet or "").strip()
    bloecke = [
        [("Firma", m.firmenname, ""), ("Anschrift", anschrift, ""), ("Telefon", m.telefon, "")],
        [("E-Mail", email, f"mailto:{email}" if email else ""),
         ("Internet", internet.split("://")[-1].rstrip("/"), internet if "://" in internet else f"https://{internet}")],
        [("Inhaber", m.inhaber, ""), ("Steuer-ID", m.ust_id, ""), ("Steuer-Nr", m.steuernummer, ""), ("EORI-Nummer", m.eori, "")],
        [(m.bankname or "Bank", m.iban_lesbar, ""), ("", "Datenschutzinformation" if m.datenschutz_url else "", m.datenschutz_url)],
    ]
    return [[z for z in block if z[1]] for block in bloecke if any(z[1] for z in block)]


def text_html(text: str) -> str:
    """Mailtext als HTML: Zeilen bleiben, Adressen werden anklickbar, der Name unter der Grußformel steht fett."""
    zeilen = text.replace("\r\n", "\n").strip("\n").split("\n")
    gruss = max((i for i, z in enumerate(zeilen) if z.strip().lower().startswith(GRUSSZEILE)), default=None)
    teile = []
    for i, zeile in enumerate(zeilen):
        inhalt = urlize(zeile, autoescape=True) if zeile.strip() else "&nbsp;"
        if gruss is not None and i > gruss and zeile.strip():
            inhalt = f'<strong style="font-size:17px">{inhalt}</strong>'
        teile.append(f'<div style="margin:0;min-height:1.45em">{inhalt}</div>')
    return "".join(teile)


def mail_html(mandant, text: str, benutzer=None, logo_quelle: str = "cid:logo") -> str:
    """Vollständige HTML-Fassung. logo_quelle: „cid:logo“ für den Versand, in der Vorschau eine Daten-Adresse; leer = ohne Logo."""
    akzent = mandant.farbe if gueltig(mandant.farbe) else STANDARD_AKZENT
    zeilen = []
    for nr, block in enumerate(fusszeilen(mandant, benutzer)):
        for bezeichnung, wert, link in block:
            inhalt = format_html('<a href="{}" style="color:#0b5cad">{}</a>', link, wert) if link else escape(wert)
            zeilen.append(
                f'<tr><td style="padding:{"12px" if nr and block[0][1] == wert else "2px"} 16px 2px 0;color:#7a7f87;white-space:nowrap;'
                f'vertical-align:top">{escape(bezeichnung)}</td>'
                f'<td style="padding:{"12px" if nr and block[0][1] == wert else "2px"} 0 2px 0;color:#30343a">{inhalt}</td></tr>')
    logo = (f'<div style="margin:22px 0 18px"><img src="{escape(logo_quelle)}" alt="{escape(mandant.firmenname)}" '
            f'style="max-height:110px;max-width:240px;height:auto;border:0"></div>') if logo_quelle else ""
    return mark_safe(
        f'<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        f'<body style="margin:0;padding:0;background:#ffffff"><div style="{SCHRIFT};font-size:15px;line-height:1.45;color:#1d2126;'
        f'max-width:720px;padding:18px 16px">{text_html(text)}{logo}'
        f'<div style="height:4px;background:{akzent};font-size:0;line-height:0">&nbsp;</div>'
        f'<div style="background:#f3f4f6;padding:12px 16px 14px">'
        f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" style="{SCHRIFT};font-size:13px;line-height:1.4;border-collapse:collapse">'
        f'{"".join(zeilen)}</table></div></div></body></html>')


def logo_daten(mandant):
    """(Bytes, Bildart) des Logos oder (None, None), wenn keines hinterlegt oder die Datei nicht lesbar ist."""
    if not mandant.logo:
        return None, None
    try:
        with mandant.logo.open("rb") as datei:
            daten = datei.read()
    except (OSError, ValueError):
        return None, None
    art = (mimetypes.guess_type(mandant.logo.name)[0] or "image/png").split("/")[-1]
    return daten, art


def html_anhaengen(nachricht, mandant, text: str, benutzer=None):
    """Hängt die gestaltete Fassung an die Mail; das Logo reist als eingebettetes Bild mit. Scheitert das, bleibt der reine Text."""
    try:
        daten, art = logo_daten(mandant)
        nachricht.attach_alternative(mail_html(mandant, text, benutzer, "cid:logo" if daten else ""), "text/html")
        if daten:
            bild = MIMEImage(daten, _subtype=art)
            bild.add_header("Content-ID", "<logo>")
            bild.add_header("Content-Disposition", "inline", filename=f"logo.{art}")
            nachricht.attach(bild)
    except Exception:  # die Mail geht notfalls ohne Gestaltung raus
        nachricht.alternatives = []
