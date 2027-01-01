import uuid
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.db import transaction
from django.db.models import Sum
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.stammdaten.models import Kunde
from apps.kern.rechte import ist_admin, nur_admin
from apps.kern.seiten import blaettern
from apps.kern.zeitlimit import OFFEN_TEXT, Zeitlimit
from apps.verkauf.mail import SAMMELVERSAND_MAX, MailFehler
from apps.verkauf.models import Beleg, Belegart
from apps.verkauf.views import mit_mandant, sicheres_ziel

from . import bank as bankmodul
from . import datev as datevmodul
from . import anzahlung as anzahlungmodul
from . import erinnerung
from . import mahnversand
from . import op_export
from . import services
from .mahntext import mail_fuer
from . import lastschrift as lastschriftmodul
from .models import Anzahlungsverrechnung, Gutschriftverrechnung, Lastschrift, Mahnung, Zahlart
from .pdf import mahnung_pdf


def betrag(text):
    """Betrag mit Komma oder Punkt; mehrdeutige Schreibweisen wie 1.234 und mehr als zwei Nachkommastellen werden abgelehnt."""
    t = (text or "").strip()
    if "," not in t and t.count(".") == 1 and len(t.split(".")[1]) == 3:
        raise ValueError(f"Betrag '{text}' ist mehrdeutig – bitte mit Komma schreiben, z. B. 1234,00.")
    try:
        wert = Decimal(t.replace(".", "").replace(",", ".") if "," in t else t)
    except InvalidOperation:
        raise ValueError(f"Ungültiger Betrag: {text}")
    if not wert.is_finite() or abs(wert) >= Decimal("1000000000"):
        raise ValueError(f"Ungültiger Betrag: {text}")
    if wert != wert.quantize(Decimal("0.01")):
        raise ValueError(f"Der Betrag darf höchstens zwei Nachkommastellen haben: {text}")
    return wert


def datum(text):
    try:
        return date.fromisoformat(text) if text else date.today()
    except ValueError:
        raise ValueError(f"Ungültiges Datum: {text}")


OP_SORTIERUNG = {
    "faellig": lambda z: (z["faellig"] or date.max, z["beleg"].pk),
    "ueberfaellig": lambda z: (z["ueberfaellig"], z["beleg"].pk),
    "offen": lambda z: (z["offen"], z["beleg"].pk),
}


def op_text(z):
    k = z["beleg"].kunde
    return " ".join([z["beleg"].nummer or "", k.name1 or "", k.name2 or "", k.nummer or ""]).lower()


@mit_mandant
def offene_posten(request):
    kunde_id = request.GET.get("kunde", "")
    kunde = Kunde.objects.filter(pk=kunde_id if kunde_id.isdigit() else None).first()
    q = request.GET.get("q", "").strip()
    sort = request.GET.get("sort", "")
    schluessel = sort.lstrip("-")
    if schluessel not in OP_SORTIERUNG:
        sort = schluessel = ""
    absteigend = sort.startswith("-")
    zeilen = sorted(services.offene_rechnungen(request.mandant, kunde) + services.offene_gutschriften(request.mandant, kunde),
                    key=lambda z: (z["beleg"].belegdatum, z["beleg"].pk))
    if schluessel:
        zeilen.sort(key=OP_SORTIERUNG[schluessel], reverse=absteigend)
    if request.GET.get("nur") == "ueberfaellig":
        zeilen = [z for z in zeilen if z["ueberfaellig"] > 0]
    for wort in q.lower().split():
        zeilen = [z for z in zeilen if wort in op_text(z)]
    if request.GET.get("ausgabe") in ("xlsx", "csv"):
        return _op_export(request, request.GET["ausgabe"], zeilen)
    summe = sum((z["offen"] for z in zeilen), Decimal("0"))
    ueberfaellig = sum((z["offen"] for z in zeilen if z["ueberfaellig"] > 0), Decimal("0"))
    gutschriften = sum((z["offen"] for z in zeilen if z["offen"] < 0), Decimal("0"))  # Guthaben der Kunden (negativ)
    summen = {"ueberfaellig": ueberfaellig, "gutschriften": gutschriften, "gesamt": summe,
              "nicht_faellig": summe - ueberfaellig - gutschriften}  # wie Mention: Fällig / Nicht fällig / Gesamt
    seite, parameter = blaettern(request, zeilen)
    Beleg.versand_markieren(z["beleg"] for z in seite)  # Versand-Symbol in der Liste
    # Knopf je Zeile: zur letzten Mahnung, sonst zum Versand des Belegs
    mahnungen = dict(Mahnung.objects.filter(beleg_id__in=[z["beleg"].pk for z in seite]).order_by("stufe").values_list("beleg_id", "pk"))
    for z in seite:
        z["mahnung_id"] = mahnungen.get(z["beleg"].pk)
    export = request.GET.copy()
    export.pop("seite", None)
    export.pop("ausgabe", None)
    # Spaltenköpfe: erster Klick aufsteigend, zweiter absteigend; übrige Filter bleiben erhalten
    basis = request.GET.copy()
    basis.pop("seite", None)
    basis.pop("sort", None)
    basis = basis.urlencode()
    kopf = {}
    for name in OP_SORTIERUNG:
        neu = "-" + name if sort == name else name
        kopf[name] = {"url": (f"?{basis}&" if basis else "?") + f"sort={neu}",
                      "pfeil": ("▼" if absteigend else "▲") if schluessel == name else ""}
    proformas = anzahlungmodul.offene_proformas(request.mandant, kunde)
    for wort in q.lower().split():
        proformas = [z for z in proformas if wort in op_text(z)]
    return render(request, "finanzen/offene_posten.html", {
        "proformas": proformas, "proformas_summe": sum((z["offen"] for z in proformas), Decimal("0")),
        "zeilen": seite, "seite": seite, "parameter": parameter, "summe": summe, "ueberfaellig": ueberfaellig, "summen": summen,
        "kunde": kunde, "nur": request.GET.get("nur", ""), "q": q, "sort": sort, "kopf": kopf,
        "export": export.urlencode(), "sammel_max": SAMMELVERSAND_MAX})


def _op_export(request, ausgabe, zeilen):
    name = f"offene-posten-{request.mandant.kurzname}-{timezone.localdate():%Y-%m-%d}".lower()
    if ausgabe == "csv":
        antwort = HttpResponse(op_export.csv_export(zeilen), content_type="text/csv; charset=utf-8")
    else:
        antwort = HttpResponse(op_export.xlsx_export(zeilen),
                               content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    antwort["Content-Disposition"] = f'attachment; filename="{name}.{ausgabe}"'
    return antwort


def vorlaeufig_gesperrt(request, *belege):
    """Zahlungen und Verrechnungen gibt es erst nach „Speichern: abschließen & Nummer vergeben“: Meldung und Rückkehr zum Beleg."""
    for b in belege:
        try:
            b.vorlaeufig_sperre("Zahlungen und Verrechnungen gehen")
        except ValueError as fehler:
            messages.error(request, str(fehler))
            return redirect("verkauf:beleg", beleg_id=b.pk)
    return None


@mit_mandant
def beleg_op(request, beleg_id):
    beleg = get_object_or_404(Beleg, pk=beleg_id, mandant=request.mandant)
    if (gesperrt := vorlaeufig_gesperrt(request, beleg)) is not None:
        return gesperrt
    offen = services.offen(beleg)
    gutschriften = []
    if beleg.art == Belegart.RECHNUNG and beleg.abgeschlossen:
        for z in services.offene_gutschriften(request.mandant, beleg.kunde):  # Gutschriften zu dieser Rechnung zuerst
            rest = -z["offen"]
            gutschriften.append({"beleg": z["beleg"], "rest": rest, "vorschlag": min(rest, offen) if offen > 0 else rest})
        gutschriften.sort(key=lambda g: g["beleg"].vorgaenger_id != beleg.pk)
    guthaben = anzahlungmodul.guthaben(beleg) if beleg.art in anzahlungmodul.GUTHABENARTEN else Decimal("0")
    quelle = beleg.art in anzahlungmodul.QUELLARTEN or guthaben > 0
    andere = []
    if guthaben > 0:  # Guthaben mit anderen offenen Rechnungen desselben Kunden verrechnen
        for z in services.offene_rechnungen(request.mandant, beleg.kunde):
            if z["offen"] > 0:
                andere.append({"beleg": z["beleg"], "offen": z["offen"], "vorschlag": min(z["offen"], guthaben)})
    ist_gs = beleg.art == Belegart.GUTSCHRIFT
    rechnungen_fuer_gs = []
    if ist_gs and beleg.abgeschlossen:  # freien Betrag der Gutschrift mit offenen Rechnungen des Kunden verrechnen (auch teilweise)
        frei = services.gutschrift_rest(beleg)
        if frei >= services.CENT:
            for z in services.offene_rechnungen(request.mandant, beleg.kunde):
                if z["offen"] >= services.CENT:
                    rechnungen_fuer_gs.append({"beleg": z["beleg"], "offen": z["offen"], "vorschlag": min(z["offen"], frei)})
            rechnungen_fuer_gs.sort(key=lambda r: r["beleg"].pk != beleg.vorgaenger_id)  # die eigene Rechnung zuerst
    return render(request, "finanzen/beleg_op.html", {
        "weg": services.zahlungsweg(beleg), "gs_rest": services.gutschrift_rest(beleg) if ist_gs else None,
        "rechnungen_fuer_gs": rechnungen_fuer_gs,
        # Kopf der Gutschrift: nur diese Gutschrift (der Zahlungsweg umfasst alle Gutschriften ihrer Rechnung)
        "gs_verrechnet": (beleg.verrechnungen.aggregate(s=Sum("betrag"))["s"] or Decimal("0")) if ist_gs else None,
        "gs_ausgezahlt": -services.bezahlt(beleg) if ist_gs else None,
        "quelle": quelle, "guthaben": guthaben, "andere_rechnungen": andere,
        # Zahlung buchen: freie Guthaben des Kunden zum Verrechnen vorschlagen (nur für offene Rechnungen)
        "kunden_guthaben": [{**g, "vorschlag": min(g["guthaben"], offen)} for g in anzahlungmodul.kunden_guthaben(
            request.mandant, beleg.kunde, ausser=beleg)] if beleg.art == Belegart.RECHNUNG and beleg.abgeschlossen and offen > 0 else [],
        "abgegebene": beleg.anzahlung_verrechnungen.select_related("rechnung", "storniert_durch") if beleg.art == Belegart.RECHNUNG else [],
        "pf_status": anzahlungmodul.proforma_status(beleg) if beleg.art == Belegart.PROFORMA else None,
        "anzahlungen": (beleg.anzahlungen if beleg.art == Belegart.RECHNUNG else beleg.anzahlung_verrechnungen)
        .select_related("quelle", "rechnung", "storniert_durch"),
        "angerechnet": services.angerechnet(beleg),
        "beleg": beleg, "zahlungen": beleg.zahlungen.all(), "bezahlt": services.bezahlt(beleg),
        "gutschrift": services.gutgeschrieben(beleg), "offen": offen, "gutschriften": gutschriften,
        "verrechnungen": beleg.gutschrift_verrechnungen.select_related("gutschrift", "storniert_durch"),
        "skonto": services.skonto(beleg), "skonto_grenze": services.skonto_grenze(beleg), "faellig": services.faellig_am(beleg), "mahnungen": beleg.mahnungen.all(), "zahlarten": Zahlart.choices,
        "heute": date.today().isoformat()})


@mit_mandant
@require_POST
def zahlung_buchen(request, beleg_id):
    beleg = get_object_or_404(Beleg, pk=beleg_id, mandant=request.mandant)
    if (gesperrt := vorlaeufig_gesperrt(request, beleg)) is not None:
        return gesperrt
    try:
        # offen_bisher: offener Betrag, den die Maske gezeigt hat; weicht er ab, wurde schon gebucht (Doppelklick)
        bisher = request.POST.get("offen_bisher")
        if "skonto" in request.POST and beleg.art == Belegart.RECHNUNG:  # Maske mit Feld Skonto: Rest von Hand gewährt oder offen
            skonto_feld = request.POST.get("skonto", "").strip()
            z, gewaehrt = services.zahlung_mit_skonto(
                beleg, betrag(request.POST.get("betrag")), betrag(skonto_feld) if skonto_feld else Decimal("0"),
                datum(request.POST.get("datum")), request.POST.get("zahlart", Zahlart.UEBERWEISUNG),
                request.POST.get("bemerkung", "").strip(), request.user, offen_bisher=betrag(bisher) if bisher else None,
                bestaetigt=request.POST.get("skonto_bestaetigt") == "1")
            rest = services.offen(beleg)
            messages.success(request, "Zahlung gebucht." + (f" {gewaehrt.betrag:.2f} € Skonto gewährt.".replace(".", ",", 1) if gewaehrt else "")
                             + (" Die Rechnung ist ausgeglichen." if abs(rest) < services.CENT else
                                f" Noch offen: {rest:.2f} €.".replace(".", ",", 1) if rest > 0 else ""))
            return redirect("finanzen:beleg", beleg_id=beleg.pk)
        z = services.zahlung_buchen(beleg, betrag(request.POST.get("betrag")), datum(request.POST.get("datum")),
                                    request.POST.get("zahlart", Zahlart.UEBERWEISUNG),
                                    request.POST.get("bemerkung", "").strip(), request.user,
                                    offen_bisher=betrag(bisher) if bisher else None)
        messages.success(request, "Zahlung gebucht." + (f" {z.skonto.betrag:.2f} € Skonto gewährt, die Rechnung ist ausgeglichen.".replace(".", ",", 1)
                                                       if z.skonto else ""))
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("finanzen:beleg", beleg_id=beleg.pk)


@mit_mandant
@require_POST
def gutschrift_auszahlen(request, beleg_id):
    """Freien Betrag einer Gutschrift direkt an den Kunden auszahlen (Entscheidung des Nutzers 19.11.2026): negative Zahlung
    auf der Gutschrift, höchstens bis zum freien Betrag. frei_bisher schützt vor Doppelklick und veralteter Seite."""
    from django.db import transaction
    gutschrift = get_object_or_404(Beleg, pk=beleg_id, mandant=request.mandant, art=Belegart.GUTSCHRIFT)
    if (gesperrt := vorlaeufig_gesperrt(request, gutschrift)) is not None:
        return gesperrt
    try:
        wert = betrag(request.POST.get("betrag"))
        if wert is None or wert <= 0:
            raise ValueError("Bitte den auszuzahlenden Betrag (größer als 0) eintragen.")
        zahlart = request.POST.get("zahlart", Zahlart.UEBERWEISUNG)
        if zahlart not in Zahlart.values or zahlart == Zahlart.SKONTO:  # Skonto ist kein Geldfluss
            raise ValueError("Bitte eine Zahlart für die Auszahlung wählen (Überweisung, Bar …).")
        with transaction.atomic():
            Beleg.objects.select_for_update().get(pk=gutschrift.pk)
            bisher = request.POST.get("frei_bisher")
            if bisher and betrag(bisher) != services.gutschrift_rest(gutschrift):
                raise ValueError("Der freie Betrag hat sich inzwischen geändert (evtl. schon ausgezahlt oder verrechnet). Bitte prüfen.")
            services.zahlung_buchen(gutschrift, -wert, datum(request.POST.get("datum")), zahlart,
                                    request.POST.get("bemerkung", "").strip() or "Auszahlung an den Kunden", request.user)
        messages.success(request, f"{wert:.2f} € aus {gutschrift} an den Kunden ausgezahlt.".replace(".", ",", 1))
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("finanzen:beleg", beleg_id=gutschrift.pk)


@mit_mandant
@require_POST
@nur_admin
def zahlung_storno(request, zahlung_id):
    from .models import Zahlung
    zahlung = get_object_or_404(Zahlung.objects.select_related("beleg"), pk=zahlung_id, mandant=request.mandant)
    try:
        services.zahlung_stornieren(zahlung, request.POST.get("grund"), request.user)
        messages.success(request, "Zahlung storniert (Gegenbuchung erstellt).")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("finanzen:beleg", beleg_id=zahlung.beleg_id)


@mit_mandant
@require_POST
def gutschrift_verrechnen(request, beleg_id):
    rechnung = get_object_or_404(Beleg, pk=beleg_id, mandant=request.mandant)
    nummer = request.POST.get("gutschrift", "")
    gutschrift = get_object_or_404(Beleg, pk=nummer if nummer.isdigit() else None, mandant=request.mandant)
    if (gesperrt := vorlaeufig_gesperrt(request, rechnung, gutschrift)) is not None:
        return gesperrt
    try:
        services.gutschrift_verrechnen(gutschrift, rechnung, betrag(request.POST.get("betrag")), request.user,
                                       betrag(request.POST.get("offen_bisher")))
        messages.success(request, f"{gutschrift} verrechnet.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    if request.POST.get("zurueck") == "gutschrift":  # von der Zahlungsseite der Gutschrift aus verrechnet
        return redirect("finanzen:beleg", beleg_id=gutschrift.pk)
    return redirect("finanzen:beleg", beleg_id=rechnung.pk)


@mit_mandant
@require_POST
@nur_admin
def verrechnung_aufheben(request, verrechnung_id):
    verrechnung = get_object_or_404(Gutschriftverrechnung, pk=verrechnung_id, mandant=request.mandant)
    try:
        services.verrechnung_aufheben(verrechnung, request.POST.get("grund"), request.user)
        messages.success(request, "Verrechnung aufgehoben (Gegenbuchung erstellt).")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("finanzen:beleg", beleg_id=verrechnung.rechnung_id)


@mit_mandant
@require_POST
def anzahlung_verrechnen(request, beleg_id):
    quelle = get_object_or_404(Beleg, pk=beleg_id, mandant=request.mandant)
    nummer = request.POST.get("rechnung", "")
    rechnung = get_object_or_404(Beleg, pk=nummer if nummer.isdigit() else None, mandant=request.mandant)
    if (gesperrt := vorlaeufig_gesperrt(request, quelle, rechnung)) is not None:
        return gesperrt
    try:
        bisher = request.POST.get("guthaben_bisher")
        anzahlungmodul.anzahlung_verrechnen(quelle, rechnung, betrag(request.POST.get("betrag")), request.user,
                                            betrag(bisher) if bisher else None)
        messages.success(request, f"Guthaben aus {quelle} mit {rechnung} verrechnet.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    zurueck = request.POST.get("zurueck", "")  # von der Zahlungsseite der Zielrechnung aus: dorthin zurück
    return redirect("finanzen:beleg", beleg_id=rechnung.pk if zurueck == "rechnung" else quelle.pk)


@mit_mandant
@require_POST
@nur_admin
def anzahlung_aufheben(request, verrechnung_id):
    verrechnung = get_object_or_404(Anzahlungsverrechnung, pk=verrechnung_id, mandant=request.mandant)
    try:
        anzahlungmodul.anzahlung_aufheben(verrechnung, request.POST.get("grund"), request.user)
        messages.success(request, "Verrechnung aufgehoben (Gegenbuchung erstellt).")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("finanzen:beleg", beleg_id=request.POST.get("zurueck") if (request.POST.get("zurueck") or "").isdigit()
                    else verrechnung.rechnung_id)


KUNDE_SALDOTEXT = "Offener Saldo (Kunde schuldet)"


def kunde_kontoauszug_daten(request, kunde):
    """Kontoauszug des Kunden im gewählten Zeitraum: (zeilen, saldo, von, bis, zeitraum_text, PDF)."""
    from .pdf import kontoauszug_pdf
    von, bis, text = services.zeitraum_aus(request.GET)
    alle, _ = services.kontoauszug(request.mandant, kunde)
    zeilen, saldo = services.zeitraum(alle, von, bis)
    pdf = lambda: kontoauszug_pdf(request.mandant, kunde, "Kunden", zeilen, saldo, KUNDE_SALDOTEXT, zeitraum_text=text)  # noqa: E731
    return zeilen, saldo, von, bis, text, pdf


def zeitraum_query(von, bis) -> str:
    from django.http import QueryDict
    q = QueryDict(mutable=True)
    if von:
        q["von"] = von.isoformat()
    if bis:
        q["bis"] = bis.isoformat()
    return q.urlencode()


@mit_mandant
def kontoauszug(request, kunde_id):
    kunde = get_object_or_404(Kunde, pk=kunde_id)
    zeilen, saldo, von, bis, text, pdf = kunde_kontoauszug_daten(request, kunde)
    if request.GET.get("format") == "pdf":
        antwort = HttpResponse(pdf(), content_type="application/pdf")
        antwort["Content-Disposition"] = f'inline; filename="Kontoauszug-{kunde.nummer}.pdf"'
        return antwort
    return render(request, "finanzen/kontoauszug.html", {"kunde": kunde, "zeilen": zeilen, "saldo": saldo, "von": von, "bis": bis,
                                                         "zeitraum": text, "query": zeitraum_query(von, bis)})


@mit_mandant
def kontoauszug_mail(request, kunde_id):
    """Kontoauszug als PDF per E-Mail an den Kunden (Wunsch des Nutzers 20.11.2026)."""
    from apps.verkauf.mail import MailFehler, anrede_ap, ausfuellen, empfaenger_vorschlag, senden_an
    from apps.verkauf.models import Mailart
    kunde = get_object_or_404(Kunde, pk=kunde_id)
    zeilen, saldo, von, bis, text, pdf = kunde_kontoauszug_daten(request, kunde)
    an, ap = empfaenger_vorschlag(kunde, kunde.ansprechpartner.all())
    betreff, mailtext = ausfuellen(request.mandant, Mailart.KONTOAUSZUG, {
        "anrede": anrede_ap(ap), "partner": kunde.name1, "nummer": kunde.nummer, "firma": request.mandant.firmenname,
        "zeitraum": text, "saldo": f"{saldo:,.2f}".replace(",", "X").replace(".", ",").replace("X", "."), "saldotext": KUNDE_SALDOTEXT})
    query = zeitraum_query(von, bis)
    zurueck = reverse("finanzen:kontoauszug", args=[kunde.pk]) + (f"?{query}" if query else "")
    if request.method == "POST":
        an, betreff, mailtext = request.POST.get("an", ""), request.POST.get("betreff", ""), request.POST.get("text", "")
        try:
            senden_an(request.mandant, an, betreff, mailtext, pdf(), f"Kontoauszug-{kunde.nummer}.pdf",
                      bezug=f"Kontoauszug {kunde.nummer}", benutzer=request.user)
            messages.success(request, f"Kontoauszug an {an} gesendet.")
            return redirect(zurueck)
        except MailFehler as fehler:
            messages.error(request, str(fehler))
    return render(request, "finanzen/partner_mail.html", {
        "titel": f"Kontoauszug an {kunde.name1} senden", "an": an, "betreff": betreff, "text": mailtext, "zurueck": zurueck,
        "anhang": f"Kontoauszug-{kunde.nummer}.pdf", "anhang_url": zurueck + ("&" if query else "?") + "format=pdf"})


@mit_mandant
def mahnwesen(request):
    bisher = Mahnung.objects.filter(beleg__mandant=request.mandant).select_related("beleg", "beleg__kunde")
    nur_offen = request.GET.get("nur") == "offen"  # weder gesendet noch gedruckt
    if nur_offen:
        bisher = bisher.filter(gesendet_am__isnull=True, gedruckt_am__isnull=True)
    wahl = {int(i) for i in request.GET.get("wahl", "").split(",") if i.isdigit()}  # vorab angehakt: zum Drucken vorgemerkt
    return render(request, "finanzen/mahnwesen.html", {
        "vorschlag": services.mahnvorschlag(request.mandant), "bisher": bisher[:200 if wahl else 50], "nur_offen": nur_offen,
        "wahl": wahl, "erinnerungen": erinnerung.kandidaten(request.mandant), "erinnerung_tage": erinnerung.ERINNERUNG_TAGE,
        "sammel_max": SAMMELVERSAND_MAX})


@mit_mandant
@require_POST
def mahnwesen_erinnern(request):
    """Zahlungserinnerungen an die angehakten Rechnungen (aus dem Mahnwesen oder den Offenen Posten); höchstens 15 je Lauf."""
    zurueck = sicheres_ziel(request, request.POST.get("zurueck")) or reverse("finanzen:mahnwesen")
    ids = {int(i) for i in request.POST.getlist("auswahl") if i.isdigit()}
    if not ids:
        messages.error(request, "Keine Rechnung ausgewählt.")
        return redirect(zurueck)
    uhr = Zeitlimit()
    gewaehlt = [z for z in erinnerung.kandidaten(request.mandant) if z["beleg"].pk in ids]
    mit_adresse = [z for z in gewaehlt if z["an"]]
    gesendet = 0
    for i, z in enumerate(mit_adresse[:SAMMELVERSAND_MAX]):
        if uhr.abgelaufen():
            messages.warning(request, f"{len(mit_adresse[:SAMMELVERSAND_MAX]) - i} Erinnerung(en): {OFFEN_TEXT}")
            break
        try:
            gesendet += erinnerung.erinnern(z, request.user)
        except MailFehler as fehler:
            messages.error(request, f"{z['beleg'].nummer} ({z['beleg'].kunde.name1}): {fehler}")
    if gesendet:
        messages.success(request, f"{gesendet} Zahlungserinnerung(en) per E-Mail gesendet.")
    ohne = [f"{z['beleg'].nummer} ({z['beleg'].kunde.name1})" for z in gewaehlt if not z["an"]]
    if ohne:
        messages.warning(request, "Ohne E-Mail-Adresse, nicht gesendet: " + ", ".join(ohne))
    if len(ids) > len(gewaehlt):
        messages.warning(request, f"{len(ids) - len(gewaehlt)} ausgewählte(r) Posten übersprungen: noch keine "
                                  f"{erinnerung.ERINNERUNG_TAGE} Tage fällig, schon erinnert oder gemahnt, Lastschrift oder keine Rechnung.")
    if len(mit_adresse) > SAMMELVERSAND_MAX:
        messages.warning(request, f"Höchstens {SAMMELVERSAND_MAX} Mails je Lauf: {len(mit_adresse) - SAMMELVERSAND_MAX} "
                                  "Erinnerung(en) sind noch offen – bitte erneut senden.")
    return redirect(zurueck)


@mit_mandant
@require_POST
def mahnungen_erstellen(request):
    """Ausgewählte Mahnungen anlegen; mit aktion=senden gleich per E-Mail verschicken (ohne Adresse: zum Druck vormerken)."""
    angelegt = []
    for eintrag in request.POST.getlist("auswahl"):  # "<beleg_id>:<stufe>"
        try:
            beleg_id, stufe = eintrag.split(":")
            beleg_id, stufe = int(beleg_id), int(stufe)
        except ValueError:
            messages.error(request, "Ungültige Auswahl für die Mahnung.")
            continue
        beleg = get_object_or_404(Beleg, pk=beleg_id, mandant=request.mandant)
        try:
            angelegt.append(services.mahnung_erstellen(beleg, int(stufe), request.user))
        except Exception as fehler:  # z. B. Stufe schon vorhanden
            messages.error(request, f"{beleg}: {fehler}")
    if not angelegt:
        return redirect("finanzen:mahnwesen")
    if request.POST.get("aktion") != "senden":
        messages.success(request, f"{len(angelegt)} Mahnung(en) erstellt – unten drucken oder per E-Mail senden.")
        return redirect("finanzen:mahnwesen")
    messages.success(request, f"{len(angelegt)} Mahnung(en) erstellt.")
    mit_adresse = [m for m in angelegt if mahnversand.empfaenger(m)]
    ohne_adresse = [m for m in angelegt if m not in mit_adresse]
    rest = mit_adresse[SAMMELVERSAND_MAX:]
    _mahnungen_mailen(request, mit_adresse[:SAMMELVERSAND_MAX] + ohne_adresse)
    if rest:
        messages.warning(request, f"Höchstens {SAMMELVERSAND_MAX} Mails je Lauf: {len(rest)} Mahnung(en) sind noch nicht "
                                  "gesendet – unten auswählen und senden.")
    vormerken = ohne_adresse or rest
    if not vormerken:
        return redirect("finanzen:mahnwesen")
    return redirect(reverse("finanzen:mahnwesen") + "?nur=offen&wahl=" + ",".join(str(m.pk) for m in vormerken))


def _mahnungen_mailen(request, mahnungen):
    """Verschickt die Mahnungen mit Standardtext; Fehler und fehlende Adressen werden gemeldet."""
    gesendet, ohne_adresse = 0, []
    for m in mahnungen:
        if not mahnversand.empfaenger(m):
            ohne_adresse.append(f"{m.beleg.nummer} ({m.beleg.kunde.name1})")
            continue
        try:
            mahnversand.mahnung_senden(m, benutzer=request.user)
            gesendet += 1
        except MailFehler as fehler:
            messages.error(request, f"{m.beleg.nummer} ({m.beleg.kunde.name1}): {fehler}")
    if gesendet:
        messages.success(request, f"{gesendet} Mahnung(en) per E-Mail gesendet.")
    if ohne_adresse:
        messages.warning(request, "Ohne E-Mail-Adresse, nicht gesendet – bitte drucken: " + ", ".join(ohne_adresse))


def mahnung_holen(request, mahnung_id):
    return get_object_or_404(Mahnung.objects.select_related("beleg", "beleg__kunde", "beleg__mandant"),
                             pk=mahnung_id, beleg__mandant=request.mandant)


@mit_mandant
def mahnung_pdf_ansicht(request, mahnung_id):
    mahnung = mahnung_holen(request, mahnung_id)
    antwort = HttpResponse(mahnung_pdf(mahnung), content_type="application/pdf")
    antwort["Content-Disposition"] = f'inline; filename="Mahnung-{mahnung.beleg.nummer}-{mahnung.stufe}.pdf"'
    return antwort


@mit_mandant
def mahnung_mail(request, mahnung_id):
    mahnung = mahnung_holen(request, mahnung_id)
    an = mahnversand.empfaenger(mahnung)
    betreff, text = mail_fuer(mahnung)
    if request.method == "POST":
        an, betreff, text = request.POST.get("an", ""), request.POST.get("betreff", ""), request.POST.get("text", "")
        try:
            mahnversand.mahnung_senden(mahnung, an, betreff, text, request.user)
            messages.success(request, f"{mahnung} versendet.")
            return redirect("finanzen:mahnwesen")
        except MailFehler as fehler:
            messages.error(request, str(fehler))
    return render(request, "finanzen/mahnung_mail.html", {"mahnung": mahnung, "an": an, "betreff": betreff, "text": text})


@mit_mandant
@require_POST
def mahnungen_sammel(request):
    """Mehrere Mahnungen auf einmal: ein gemeinsames PDF zum Drucken oder Sammelversand nach bestätigter Übersicht."""
    ids = [int(i) for i in request.POST.getlist("mahnung") if i.isdigit()]
    mahnungen = list(Mahnung.objects.filter(pk__in=ids, beleg__mandant=request.mandant)
                     .select_related("beleg", "beleg__kunde", "beleg__mandant", "beleg__ansprechpartner").order_by("beleg__kunde__name1", "id"))
    if not mahnungen:
        messages.error(request, "Keine Mahnung ausgewählt.")
        return redirect("finanzen:mahnwesen")
    if request.POST.get("aktion") == "drucken":
        antwort = HttpResponse(mahnversand.sammel_pdf(mahnungen), content_type="application/pdf")
        antwort["Content-Disposition"] = f'inline; filename="Mahnungen-{timezone.localdate():%Y-%m-%d}.pdf"'
        return antwort
    if not request.POST.get("bestaetigt"):  # erst die Übersicht mit Empfängern zeigen
        zeilen = [{"mahnung": m, "an": mahnversand.empfaenger(m), "betreff": mail_fuer(m)[0]} for m in mahnungen]
        frei = SAMMELVERSAND_MAX  # vorausgewählt werden die ersten 15 noch nicht gesendeten mit Adresse
        for z in zeilen:
            z["gewaehlt"] = bool(z["an"]) and not z["mahnung"].gesendet_am and frei > 0
            frei -= z["gewaehlt"]
        return render(request, "finanzen/mahnung_sammelversand.html", {
            "zeilen": zeilen, "sendbar": sum(1 for z in zeilen if z["an"]), "ohne": sum(1 for z in zeilen if not z["an"]),
            "max": SAMMELVERSAND_MAX})
    if sum(1 for m in mahnungen if mahnversand.empfaenger(m)) > SAMMELVERSAND_MAX:
        messages.error(request, f"Höchstens {SAMMELVERSAND_MAX} Mahnungen je Versand – nichts gesendet. Bitte in mehreren Durchgängen senden.")
        return redirect("finanzen:mahnwesen")
    _mahnungen_mailen(request, mahnungen)
    return redirect("finanzen:mahnwesen")


# ---- Lieferanten: dieselbe Liste wie Einkauf → Lieferantenbelege → Rechnungen, nach Aufgabe getrennt -----------

def op_lieferanten(request):
    """Offene Posten Lieferanten: unbezahlte Rechnungen, Rechnung erfassen, E-Rechnung einlesen."""
    from apps.einkauf.views import rechnungen
    return rechnungen(request, sicht="op")


def zahlungen_lieferanten(request):
    """Zahlungen Lieferanten: Rechnungen auswählen, SEPA-Datei erzeugen, exportierte bis zur Buchung verfolgen."""
    from apps.einkauf.views import rechnungen
    return rechnungen(request, sicht="zahlung")


# ---- Zahlungsabgleich (Bankauszug) -------------------------------------------------------------

@mit_mandant
def bank(request):
    from .models import Bankumsatz
    if request.method == "POST":
        datei = request.FILES.get("datei")
        if not datei:
            messages.error(request, "Bitte eine CSV- oder CAMT-XML-Datei wählen.")
        else:
            try:
                erg = bankmodul.importiere(request.mandant, datei.name, datei.read(), request.user)
                messages.success(request, f"{erg['gelesen']} Umsätze gelesen: {erg['neu']} neu, {erg['doppelt']} schon vorhanden, "
                                          f"{erg['automatisch']} automatisch zugeordnet."
                                          + (f" Bei {erg['ergaenzt']} offenen Umsätzen wurde der Verwendungszweck ergänzt."
                                             if erg.get("ergaenzt") else ""))
            except bankmodul.ImportFehler as fehler:
                messages.error(request, f"Import fehlgeschlagen: {fehler}")
        return redirect("finanzen:bank")
    status = request.GET.get("status", "offen")
    umsaetze = Bankumsatz.objects.filter(mandant=request.mandant)
    if status in ("offen", "zugeordnet", "ignoriert"):
        umsaetze = umsaetze.filter(status=status)
    seite, parameter = blaettern(request, umsaetze.select_related("vorschlag", "vorschlag__kunde", "zahlung").prefetch_related("zahlungen__beleg", "gutschrift_zahlungen__gutschrift", "lieferantenrechnungen__lieferant", "lieferantenteilzahlungen__rechnung__lieferant"))
    from apps.einkauf import services as einkauf_services
    gutschriften = einkauf_services.offene_gutschriften(request.mandant)  # Eingang eines Lieferanten statt Kundenzahlung
    from . import bank_lieferanten
    abgleich = bank_lieferanten.Abgleich(request.mandant)
    for u in seite:
        u.lieferanten_auswahl = bank_lieferanten.auswahl(u, abgleich) if u.status == "offen" and u.betrag < 0 else []
        u.lieferanten_vorschlag = any(v for _, _, v in u.lieferanten_auswahl)
        # warum nur Vorschlag: offener Betrag der vorgeschlagenen Rechnung (0 = schon bezahlt, z. B. doppelte Zahlung)
        u.vorschlag_offen = services.offen(u.vorschlag) if u.status == "offen" and u.betrag > 0 and u.vorschlag_id else None
        u.lieferanten_zuordnung = bank_lieferanten.zuordnung(u) if u.status == "zugeordnet" and u.betrag < 0 else []
        u.gutschrift_vorschlag = {g.pk for g, _ in bankmodul.gutschrift_treffer(u, gutschriften)} if u.status == "offen" else set()
        u.gutschrift_auswahl = [g for g in gutschriften if g.restguthaben >= u.betrag] if u.status == "offen" and u.betrag > 0 else []
    from . import bank_upload
    upload_aktiv = bank_upload.eingerichtet(request.mandant)
    automatisch = Bankumsatz.objects.filter(mandant=request.mandant, importiert_von__isnull=True).order_by("-importiert_am").first() if upload_aktiv else None
    return render(request, "finanzen/bank.html", {
        "umsaetze": seite, "seite": seite, "parameter": parameter, "status": status,
        "upload_aktiv": upload_aktiv, "upload_zuletzt": automatisch.importiert_am if automatisch else None,
        "upload_adresse": request.build_absolute_uri(reverse("finanzen:bank_upload", args=[request.mandant.kurzname]))})


@mit_mandant
@require_POST
def bank_zuordnen(request, umsatz_id):
    from .models import Bankumsatz
    umsatz = get_object_or_404(Bankumsatz, pk=umsatz_id, mandant=request.mandant)
    if request.POST.get("aktion") in ("ignorieren", "oeffnen"):
        # Unter Zeilensperre und nur aus dem passenden Status: ein inzwischen gebuchter Umsatz (anderer Tab, „Nachbuchen“)
        # darf nicht über „Ignorieren → Wieder öffnen“ erneut offen werden – sonst würde derselbe Eingang doppelt gebucht.
        with transaction.atomic():
            umsatz = Bankumsatz.objects.select_for_update().get(pk=umsatz.pk)
            gebucht = umsatz.status == Bankumsatz.ZUGEORDNET or umsatz.zahlungen.filter(storno_zu__isnull=True, storniert_durch__isnull=True).exists()
            if gebucht:
                messages.error(request, "Dieser Umsatz ist bereits gebucht und bleibt zugeordnet. "
                                        "Zum Korrigieren die Zahlung an der Rechnung stornieren.")
            elif request.POST["aktion"] == "ignorieren" and umsatz.status == Bankumsatz.OFFEN:
                umsatz.status, umsatz.ohne_automatik = Bankumsatz.IGNORIERT, True  # von Hand ignoriert: bleibt es auch
                umsatz.save(update_fields=["status", "ohne_automatik"])
            elif request.POST["aktion"] == "oeffnen" and umsatz.status == Bankumsatz.IGNORIERT:
                umsatz.status = Bankumsatz.OFFEN
                umsatz.save(update_fields=["status"])
        return redirect("finanzen:bank")
    if request.POST.get("lieferantenzahlung"):  # Abbuchung = Zahlung an einen Lieferanten (Rechnung oder SEPA-Export)
        from apps.einkauf.models import Lieferantenrechnung, Zahlungslauf
        from . import bank_lieferanten
        art, _, nr = request.POST["lieferantenzahlung"].partition(":")
        try:
            if art == "lauf" and nr.isdigit() and (lauf := Zahlungslauf.objects.filter(pk=nr, mandant=request.mandant).first()):
                teile = bank_lieferanten.lauf_buchen(umsatz, lauf, request.user)
            elif art == "re" and nr.isdigit() and (rechnung := Lieferantenrechnung.objects.filter(pk=nr, mandant=request.mandant).first()):
                teile = bank_lieferanten.rechnung_buchen(umsatz, rechnung, request.user)
            else:
                raise ValueError("Lieferantenrechnung nicht gefunden.")
            messages.success(request, "Gebucht: " + ", ".join(
                f"{b:.2f} € {'als Teilzahlung ' if t else ''}auf {r.rechnungsnummer} ({r.lieferant.name1})".replace(".", ",") for r, b, t in teile) + ".")
        except ValueError as fehler:
            messages.error(request, str(fehler))
        return redirect("finanzen:bank")
    if request.POST.get("gutschrift"):  # Eingang eines Lieferanten auf eine Lieferanten-Gutschrift
        from apps.einkauf.models import Lieferantengutschrift
        gid = request.POST["gutschrift"]
        gutschrift = Lieferantengutschrift.objects.filter(pk=gid, mandant=request.mandant).first() if gid.isdigit() else None
        if gutschrift is None:
            messages.error(request, "Gutschrift nicht gefunden.")
        else:
            try:
                z = bankmodul.gutschrift_zuordnen(umsatz, gutschrift, request.user)
                messages.success(request, f"Gebucht: {z.betrag:.2f} € auf Gutschrift {gutschrift.nummer} ({gutschrift.lieferant.name1}).".replace(".", ","))
            except ValueError as fehler:
                messages.error(request, str(fehler))
        return redirect("finanzen:bank")
    eingabe = request.POST.get("rechnung", "").strip().upper()
    nummern = [n for n in eingabe.replace(";", ",").replace(" ", ",").split(",") if n]  # mehrere Nummern: Betrag wird verteilt
    belege, fehlend = [], []
    for nummer in nummern:
        beleg = Beleg.objects.filter(mandant=request.mandant, art__in=(Belegart.RECHNUNG, Belegart.PROFORMA), nummer=nummer,
                                     abgeschlossen=True).first()
        (belege if beleg else fehlend).append(beleg or nummer)
    if not nummern and umsatz.vorschlag:
        belege = [umsatz.vorschlag]
    if fehlend or not belege:
        messages.error(request, f"Rechnung oder Proforma '{', '.join(fehlend) or eingabe}' nicht gefunden.")
    else:
        try:
            teile = bankmodul.zuordnen(umsatz, belege, request.user)
            messages.success(request, "Gebucht: " + ", ".join(f"{t:.2f} € auf {b.nummer}".replace(".", ",") for b, t in teile) + ".")
        except ValueError as fehler:
            messages.error(request, str(fehler))
    return redirect("finanzen:bank")


@mit_mandant
@require_POST
def bank_nachbuchen(request):
    """Offene Eingänge mit Rechnungsnummer erneut buchen (Teilzahlungen und Aufteilung, auch aus älteren Importen)."""
    try:
        anzahl = bankmodul.vorschlaege_nachbuchen(request.mandant, request.user)
        messages.success(request, f"{anzahl} Eingang/Eingänge nachgebucht." if anzahl else "Nichts nachzubuchen: offene Eingänge ohne passende Rechnungsnummer oder mit Überzahlung bleiben zur Prüfung.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("finanzen:bank")


# ---- Kassenbuch ------------------------------------------------------------------------------

@mit_mandant
def kassenbuch(request):
    from .models import Kassenbuch
    tokens = request.session.get("kassen_tokens", [])
    if request.method == "POST":
        try:
            token = request.POST.get("token")
            if token is not None:  # Formular-Token nur einmal einlösbar: Doppelklick bucht nicht doppelt
                if token not in tokens:
                    raise ValueError("Dieser Eintrag wurde bereits gebucht oder die Seite ist veraltet. Bitte das Kassenbuch prüfen.")
                tokens.remove(token)
                request.session["kassen_tokens"] = tokens
            summe = betrag(request.POST.get("betrag"))
            if summe <= 0:
                raise ValueError("Betrag muss positiv sein.")
            if request.POST.get("art") == "A" and summe > services.kassenstand(request.mandant):
                raise ValueError("Die Ausgabe übersteigt den Kassenstand – die Kasse darf nicht ins Minus laufen.")
            services.kasse_buchen(request.mandant, request.POST.get("art"), summe, request.POST.get("text", "").strip() or "Kassenbuchung",
                                  datum(request.POST.get("datum")), None, request.user)
            messages.success(request, "Gebucht.")
        except ValueError as fehler:
            messages.error(request, str(fehler))
        return redirect("finanzen:kassenbuch")
    token = uuid.uuid4().hex
    request.session["kassen_tokens"] = (tokens + [token])[-20:]
    seite, parameter = blaettern(request, Kassenbuch.objects.filter(mandant=request.mandant))
    return render(request, "finanzen/kassenbuch.html", {
        "token": token, "eintraege": seite, "seite": seite, "parameter": parameter, "stand": services.kassenstand(request.mandant),
        "heute": date.today().isoformat()})


# ---- DATEV -------------------------------------------------------------------------------------

@mit_mandant
def datev_export(request):
    heute = date.today()
    if request.method == "POST":
        try:
            von, bis = datum(request.POST.get("von")), datum(request.POST.get("bis"))
        except ValueError as fehler:
            messages.error(request, str(fehler))
            return redirect("finanzen:datev")
        antwort = HttpResponse(datevmodul.export(request.mandant, von, bis), content_type="text/csv; charset=cp1252")
        antwort["Content-Disposition"] = f'attachment; filename="EXTF_Buchungsstapel_{request.mandant.kurzname}_{von:%Y%m%d}_{bis:%Y%m%d}.csv"'
        return antwort
    vormonat = heute.replace(day=1) - timedelta(days=1)  # die Belegliste geht nach Monatsende an das Kontierungsbüro
    return render(request, "finanzen/datev.html", {"von": heute.replace(day=1).isoformat(), "bis": heute.isoformat(),
                                                   "monat": f"{vormonat:%Y-%m}"})


@mit_mandant
@require_POST
def datev_belegliste(request):
    """Belegliste für das Kontierungsbüro: ein Monat, Eingang (Lieferanten) oder Ausgang (Kunden), siehe kontierung.py."""
    import calendar

    from . import kontierung
    try:
        jahr, monat = (int(t) for t in request.POST.get("monat", "").split("-"))
        von = date(jahr, monat, 1)
    except ValueError:
        messages.error(request, "Bitte einen Monat wählen.")
        return redirect("finanzen:datev")
    bis = von.replace(day=calendar.monthrange(jahr, monat)[1])
    art = "eingang" if request.POST.get("art") == "eingang" else "ausgang"
    zeilen = (kontierung.eingang if art == "eingang" else kontierung.ausgang)(request.mandant, von, bis)
    antwort = HttpResponse(kontierung.csv_datei(zeilen), content_type="text/csv; charset=utf-8")
    antwort["Content-Disposition"] = f'attachment; filename="{art}-wwok-{request.mandant.kurzname.lower()}-{von:%Y-%m}.csv"'
    return antwort


@mit_mandant
def lastschrift(request):
    """Offene Rechnungen zum Einzug per SEPA-Basis-Lastschrift auswählen."""
    # je Rechnung die laufende Lastschrift: ihr Datum steht in der Tabelle, solange es steht, lässt sich keine Datei erzeugen
    gezogen = {ls.beleg_id: ls for ls in Lastschrift.objects.filter(mandant=request.mandant, aufgehoben=False).order_by("erstellt_am")}
    zeilen, heute = [], timezone.localdate()
    for z in services.offene_rechnungen(request.mandant):
        if z["offen"] <= 0:  # Überzahlung lässt sich nicht einziehen
            continue
        if not z["beleg"].kunde.lastschrift:  # nur Kunden mit Haken „Lastschrift“ (Wunsch des Nutzers 10.12.2026)
            continue
        z["fehlt"] = lastschriftmodul.mandat_fehlt(z["beleg"].kunde)
        zb = z["beleg"].zahlungsbedingung  # Mandat erst nach der Rechnung erteilt: Einzug möglich, aber mit Hinweis
        z["ohne_lastschrift"] = (zb.bezeichnung if zb else "ohne Zahlungsbedingung") if not (zb and zb.lastschrift) else ""
        z["lastschrift"] = gezogen.get(z["beleg"].pk)
        z["gezogen"] = z["lastschrift"] is not None
        z["ist_faellig"] = z["faellig"] <= heute  # fällig: rot (Wunsch des Nutzers 10.12.2026)
        zeilen.append(z)
    morgen = date.today() + timedelta(days=1)
    return render(request, "finanzen/lastschrift.html", {
        "zeilen": zeilen, "einzug": morgen.isoformat(), "darf_zuruecksetzen": ist_admin(request.user),
        "historie": Lastschrift.objects.filter(mandant=request.mandant).select_related("beleg__kunde", "zahlung")[:50],
        "glaeubiger_fehlt": not request.mandant.glaeubiger_id or not request.mandant.iban})


@mit_mandant
@require_POST
def lastschrift_export(request):
    from apps.einkauf.sepa import SepaFehler
    belege = Beleg.objects.filter(pk__in=request.POST.getlist("auswahl"), mandant=request.mandant,
                                  art=Belegart.RECHNUNG, abgeschlossen=True).select_related("kunde")
    try:
        einzug = datum(request.POST.get("einzug"))
        ohne = sorted(b.nummer for b in belege if not b.kunde.lastschrift)
        if ohne:
            raise ValueError("Beim Kunden ist „Lastschrift“ nicht angehakt: " + ", ".join(ohne))
        bereits = set(Lastschrift.objects.filter(beleg__in=belege, aufgehoben=False).values_list("beleg__nummer", flat=True))
        if bereits:
            raise ValueError("Für diese Rechnungen wurde schon eine Lastschriftdatei erzeugt: " + ", ".join(sorted(bereits))
                             + ". Zum erneuten Erzeugen zuerst das Datum in der Spalte „SEPA erzeugt“ zurücksetzen.")
        zeilen = [(b, services.offen(b), lastschriftmodul.sequenz(b.kunde, request.mandant)) for b in belege]
        daten, msg_id = lastschriftmodul.erzeuge(request.mandant, zeilen, einzug)
    except (SepaFehler, ValueError) as fehler:
        messages.error(request, str(fehler))
        return redirect("finanzen:lastschrift")
    for b, betrag, seq in zeilen:
        Lastschrift.objects.create(mandant=request.mandant, beleg=b, betrag=betrag, einzugsdatum=einzug,
                                   mandatsreferenz=b.kunde.sepa_mandatsreferenz, sequenz=seq, datei=msg_id,
                                   benutzer=request.user)
    antwort = HttpResponse(daten, content_type="application/xml")
    antwort["Content-Disposition"] = f'attachment; filename="Lastschrift_{request.mandant.kurzname}_{einzug:%Y%m%d}.xml"'
    return antwort


@mit_mandant
@require_POST
@nur_admin
def lastschrift_aufheben(request, ls_id):
    ls = get_object_or_404(Lastschrift, pk=ls_id, mandant=request.mandant)
    try:
        gebucht = ls.zahlung_id is not None
        services.lastschrift_aufheben(ls, request.POST.get("grund"), request.user)
        messages.success(request, f"Lastschrift {ls.beleg.nummer} aufgehoben" + (", die gebuchte Zahlung ist storniert" if gebucht else "")
                         + " – die Rechnung kann erneut eingezogen werden.")
    except ValueError as fehler:
        messages.error(request, str(fehler))
    return redirect("finanzen:lastschrift")
