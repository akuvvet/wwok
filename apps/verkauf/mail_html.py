"""
Gestaltete Fassung jeder ausgehenden Mail (Wunsch des Nutzers 15.12.2026): Text und darunter eine Visitenkarte mit Logo des
Mandanten, Unterschrift des Benutzers, Kontaktknöpfen und den Pflichtangaben (Anschrift, Inhaber, Steuer, Bank, Datenschutz). Alle Angaben kommen aus
Verwaltung → Mandanten; leere Angaben entfallen. Der reine Text bleibt als zweite Fassung in der Mail.
"""
import mimetypes
from email.mime.image import MIMEImage

from django.utils.html import escape, format_html, urlize
from django.utils.safestring import mark_safe

from apps.kern.layout import STANDARD_AKZENT, gueltig, kontrast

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


def text_html(text: str) -> str:
    """Mailtext als HTML: Zeilen bleiben, Adressen werden anklickbar; Eingaben werden nie als HTML übernommen."""
    zeilen = text.replace("\r\n", "\n").strip("\n").split("\n")
    return "".join(f'<div style="margin:0;min-height:1.45em">{urlize(z, autoescape=True) if z.strip() else "&nbsp;"}</div>' for z in zeilen)


def _gruss_trennen(text: str) -> tuple:
    """(Text ohne den Namen unter der Grußformel, Name) – der Name steht in der Visitenkarte statt im Text."""
    zeilen = text.replace("\r\n", "\n").strip("\n").split("\n")
    gruss = max((i for i, z in enumerate(zeilen) if z.strip().lower().startswith(GRUSSZEILE)), default=None)
    name = next((i for i in range(gruss + 1, len(zeilen)) if zeilen[i].strip()), None) if gruss is not None else None
    if name is None:
        return text, ""
    return "\n".join(zeilen[:gruss + 1] + zeilen[name + 1:]), zeilen[name].strip()


def mail_html(mandant, text: str, benutzer=None, logo_quelle: str = "cid:logo") -> str:
    """Vollständige HTML-Fassung mit der Unterschrift als Visitenkarte (Entscheidung des Nutzers 15.12.2026): Logo, Name,
    Kontaktknöpfe in der Mandantenfarbe, Pflichtangaben klein darunter.
    logo_quelle: „cid:logo“ für den Versand, in der Vorschau eine Daten-Adresse; leer = ohne Logo."""
    m = mandant
    akzent = m.farbe if gueltig(m.farbe) else STANDARD_AKZENT
    auf_akzent = "#ffffff" if kontrast("#ffffff", akzent) >= 3 else "#1d2126"
    rumpf, name = _gruss_trennen(text)
    name = name or benutzername(benutzer) or m.firmenname
    email = kontakt_email(m, benutzer)
    internet = (m.internet or "").strip()
    netz_text = internet.split("://")[-1].rstrip("/")
    netz_link = internet if "://" in internet else f"https://{internet}"
    telefon_link = "tel:" + "".join(z for z in (m.telefon or "") if z.isdigit() or z == "+")

    def knopf(text_, link, gefuellt):
        stil = (f"background:{akzent};color:{auf_akzent};border:1px solid {akzent}" if gefuellt
                else f"background:#ffffff;color:#1d2126;border:1px solid #c9ced6")
        return format_html('<td style="padding:0 8px 8px 0"><a href="{}" style="display:inline-block;padding:8px 14px;border-radius:999px;'
                           'font-size:13px;font-weight:bold;text-decoration:none;white-space:nowrap;{}">{}</a></td>', link, stil, text_)
    knoepfe = "".join(k for k in (
        knopf(f"\u260e {m.telefon}", telefon_link, True) if m.telefon else "",
        knopf("\u2709 E-Mail schreiben", f"mailto:{email}", False) if email else "",
        knopf(f"\u2197 {netz_text}", netz_link, False) if internet else "") if k)
    logo = (f'<td style="padding:16px 18px 16px 16px;vertical-align:middle;width:1%"><img src="{escape(logo_quelle)}" alt="{escape(m.firmenname)}" '
            f'style="max-height:84px;max-width:150px;height:auto;border:0;display:block"></td>') if logo_quelle else ""
    anschrift = ", ".join(t for t in (m.strasse, f"{m.plz} {m.ort}".strip()) if t)
    pflicht = [escape(t) for t in (
        m.firmenname, anschrift, f"Inhaber {m.inhaber}" if m.inhaber else "", f"USt-ID {m.ust_id}" if m.ust_id else "",
        f"Steuer-Nr {m.steuernummer}" if m.steuernummer else "", f"EORI {m.eori}" if m.eori else "",
        f"{m.bankname or 'Bank'} {m.iban_lesbar}" if m.iban else "") if t]
    if m.datenschutz_url:
        pflicht.append(format_html('<a href="{}" style="color:#7a7f87">Datenschutzinformation</a>', m.datenschutz_url))
    return mark_safe(
        f'<!doctype html><html lang="de"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>'
        f'<body style="margin:0;padding:0;background:#ffffff"><div style="{SCHRIFT};font-size:15px;line-height:1.45;color:#1d2126;'
        f'max-width:640px;padding:18px 16px">{text_html(rumpf)}'
        f'<table role="presentation" cellpadding="0" cellspacing="0" border="0" width="100%" style="{SCHRIFT};margin-top:16px;'
        f'border-collapse:separate;border:1px solid #e3e6ea;border-left:5px solid {akzent};border-radius:10px;background:#fafbfc"><tr>{logo}'
        f'<td style="padding:16px 16px 8px {"0" if logo else "16px"};vertical-align:middle">'
        f'<div style="font-size:19px;font-weight:bold;line-height:1.2;color:#1d2126">{escape(name)}</div>'
        f'<div style="font-size:13px;color:{akzent};font-weight:bold;letter-spacing:.04em;text-transform:uppercase;margin:3px 0 12px">'
        f'{"" if name == m.firmenname else escape(m.firmenname)}&nbsp;</div>'
        f'<table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>{knoepfe}</tr></table></td></tr></table>'
        f'<div style="font-size:11px;line-height:1.6;color:#7a7f87;padding:10px 4px 0">'
        f'{" &nbsp;·&nbsp; ".join(f"""<span style="white-space:nowrap">{t}</span>""" for t in pflicht)}</div>'
        f'</div></body></html>')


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
