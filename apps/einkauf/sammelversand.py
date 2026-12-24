"""Sammelaktionen im Einkauf (Wunsch des Inhabers 24.12.2026): Bestellentwürfe abschließen und an die Lieferanten mailen,
Zahlungsavis an alle Lieferanten eines SEPA-Laufs. Gesendet wird nur auf Klick, höchstens SAMMELVERSAND_MAX Mails je Lauf,
jede Bestellung bzw. jeder Lieferant in eigener Transaktion. Muster: verkauf/nachfassen.py."""
from django.db import transaction

from apps.kern.zeitlimit import OFFEN_TEXT, Zeitlimit
from apps.stammdaten.models import Lieferant
from apps.verkauf.mail import SAMMELVERSAND_MAX, MailFehler, anrede_ap, ausfuellen, empfaenger_vorschlag, senden_an
from apps.verkauf.models import Mailart, MailVersand

from . import services
from .models import BestellStatus, Bestellung
from .pdf import bestellung_pdf


def euro_text(betrag) -> str:
    return f"{betrag:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


# ---- Bestellungen ----------------------------------------------------------------------------------

def bestell_empfaenger(b) -> str:
    """Ansprechpartner der Bestellung, sonst der erste des Lieferanten mit E-Mail, sonst die Firmen-E-Mail."""
    ap = (b.ansprechpartner if b.ansprechpartner_id and b.ansprechpartner.email else None) \
        or services.lieferant_ansprechpartner(b.mandant, b.lieferant).exclude(email="").first()
    return (ap.email if ap else b.lieferant.email) or ""


def bestellmail(b):
    """(Betreff, Text) aus der Mailvorlage „Lieferant“."""
    return ausfuellen(b.mandant, Mailart.LIEFERANT, {
        "anrede": "Sehr geehrte Damen und Herren", "nummer": b.nummer, "firma": b.mandant.firmenname,
        "lieferant": b.lieferant.name1})


def bestellung_senden(b, an, benutzer=None) -> bool:
    """Schickt die Bestellung mit PDF und markiert sie als bestellt. False: inzwischen nicht mehr offen (nichts gesendet).
    Bei MailFehler bleibt die Bestellung wie sie war, der Fehlversuch steht im Mailprotokoll."""
    fehler = None
    with transaction.atomic():
        neu = Bestellung.objects.select_for_update().get(pk=b.pk)  # Sperre gegen Doppelsenden
        if neu.status != BestellStatus.ENTWURF:
            return False
        services.bestellen_pruefen(neu)
        betreff, text = bestellmail(b)
        try:
            senden_an(b.mandant, an, betreff, text, bestellung_pdf(b), f"{b.nummer}.pdf", bezug=b.nummer, benutzer=benutzer)
        except MailFehler as e:  # erst nach der Transaktion weiterreichen, sonst ginge der Protokolleintrag verloren
            fehler = e
        else:
            services.bestellen(neu)
    if fehler:
        raise fehler
    return True


def bestellungen_abschliessen_und_senden(mandant, ids, benutzer=None) -> list:
    """Ergebnis je ausgewählter Bestellung: {bestellung, stand, meldung}; stand „gesendet“, „ohne_adresse“, „rest“ oder „fehler“.
    Ohne E-Mail-Adresse wird nur abgeschlossen (Nummer), sie bleibt „noch zu senden“. Über die Höchstzahl hinaus bleibt
    die Bestellung unberührt."""
    ergebnis, mails, uhr = [], 0, Zeitlimit()
    for b in Bestellung.objects.filter(mandant=mandant, pk__in=ids).select_related("lieferant", "mandant", "ansprechpartner") \
            .order_by("lieferant__name1", "pk"):
        zeile = {"bestellung": b, "stand": "fehler", "meldung": ""}
        ergebnis.append(zeile)
        if b.status != BestellStatus.ENTWURF:
            zeile["meldung"] = f"Nicht mehr offen ({b.get_status_display()}) – nichts gesendet."
            continue
        an = bestell_empfaenger(b)
        if an and mails >= SAMMELVERSAND_MAX:
            zeile.update(stand="rest", meldung=f"Noch nicht bearbeitet: höchstens {SAMMELVERSAND_MAX} Mails je Lauf.")
            continue
        if an and uhr.abgelaufen():
            zeile.update(stand="rest", meldung=OFFEN_TEXT)
            continue
        try:
            services.bestellung_abschliessen(b)  # nur vorläufige bekommen hier ihre Nummer
            services.bestellen_pruefen(b)
            if not an:
                zeile.update(stand="ohne_adresse",
                             meldung="Ohne E-Mail-Adresse: noch zu senden bzw. als bestellt markieren.")
                continue
            mails += 1  # auch ein Fehlversuch zählt beim Mailanbieter
            if bestellung_senden(b, an, benutzer):
                zeile.update(stand="gesendet", meldung=f"An {an} gesendet, als bestellt markiert.")
            else:
                zeile["meldung"] = "Inzwischen nicht mehr offen – nichts gesendet."
        except (MailFehler, ValueError) as fehler:
            zeile["meldung"] = str(fehler)
    return ergebnis


def entwuerfe(mandant, ids=None) -> list:
    """Offene Bestellentwürfe je Lieferant: {lieferant, bestellungen, summe}; jede Bestellung mit „an“ (Empfänger)."""
    liste = Bestellung.objects.filter(mandant=mandant, status=BestellStatus.ENTWURF, positionen__isnull=False).distinct() \
        .select_related("lieferant", "mandant", "ansprechpartner").prefetch_related("positionen__artikel")
    if ids:
        liste = liste.filter(pk__in=ids)
    gruppen = {}
    for b in liste.order_by("lieferant__name1", "lieferant_id", "pk"):
        b.an = bestell_empfaenger(b)
        g = gruppen.setdefault(b.lieferant_id, {"lieferant": b.lieferant, "bestellungen": [], "summe": 0})
        g["bestellungen"].append(b)
        g["summe"] += b.summe_netto
    return list(gruppen.values())


# ---- Zahlungsavis ----------------------------------------------------------------------------------

def avis_bezug(lieferant) -> str:
    """Kennzeichen im Mailprotokoll (auch beim einzelnen Senden)."""
    return f"Zahlungsavis {lieferant.nummer}"


def avis_empfaenger(mandant, lieferant):
    return empfaenger_vorschlag(lieferant, services.lieferant_ansprechpartner(mandant, lieferant))


def avis_mail(mandant, lieferant, rechnungen, datum, avis):
    """(An, Betreff, Text, Dateiname) für das Zahlungsavis."""
    an, ap = avis_empfaenger(mandant, lieferant)
    betreff, text = ausfuellen(mandant, Mailart.ZAHLUNGSAVIS, {
        "anrede": anrede_ap(ap), "lieferant": lieferant.name1, "firma": mandant.firmenname, "datum": f"{datum:%d.%m.%Y}",
        "betrag": euro_text(avis["summe"]["zahlung"]), "anzahl": len(rechnungen),
        "rechnungen": ", ".join(r.rechnungsnummer for r in rechnungen)})
    return an, betreff, text, f"Zahlungsavis-{lieferant.nummer}-{datum:%Y%m%d}.pdf"


def avis_schon_gesendet(mandant, lieferant, seit) -> bool:
    """Laut Mailprotokoll seit dem SEPA-Lauf (`seit`) schon erfolgreich gesendet?"""
    return seit is not None and MailVersand.objects.filter(mandant=mandant, bezug=avis_bezug(lieferant), erfolgreich=True,
                                                           zeitpunkt__gte=seit).exists()


def avis_an_alle(mandant, gruppen, datum, seit, benutzer=None) -> dict:
    """gruppen: je Lieferant {lieferant, rechnungen} des letzten SEPA-Laufs. Rückgabe: {gesendet, schon, ohne_adresse, rest,
    zeit (Listen von Lieferanten; zeit = wegen der Zeitgrenze noch offen), fehler (Liste (Lieferant, Text))}."""
    from apps.finanzen.pdf import zahlungsavis_pdf
    e = {"gesendet": [], "schon": [], "ohne_adresse": [], "rest": [], "zeit": [], "fehler": []}
    versuche, uhr = 0, Zeitlimit()
    for g in gruppen:
        lieferant, rechnungen, fehler = g["lieferant"], g["rechnungen"], None
        with transaction.atomic():
            Lieferant.objects.select_for_update().get(pk=lieferant.pk)  # Sperre gegen gleichzeitiges Doppelsenden
            if avis_schon_gesendet(mandant, lieferant, seit):
                e["schon"].append(lieferant)
                continue
            if not avis_empfaenger(mandant, lieferant)[0]:
                e["ohne_adresse"].append(lieferant)
                continue
            if versuche >= SAMMELVERSAND_MAX:
                e["rest"].append(lieferant)
                continue
            if uhr.abgelaufen():
                e["zeit"].append(lieferant)
                continue
            versuche += 1
            avis = services.zahlungsavis(rechnungen, datum)
            an, betreff, text, dateiname = avis_mail(mandant, lieferant, rechnungen, datum, avis)
            try:
                senden_an(mandant, an, betreff, text, zahlungsavis_pdf(mandant, lieferant, avis), dateiname,
                          bezug=avis_bezug(lieferant), benutzer=benutzer)
                e["gesendet"].append(lieferant)
            except MailFehler as f:
                fehler = f
        if fehler:
            e["fehler"].append((lieferant, str(fehler)))
    return e
