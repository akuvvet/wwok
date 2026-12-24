import re
from datetime import date
from decimal import Decimal

from django.contrib import messages
from django.db.models import Q
from django.http import FileResponse, Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.views.decorators.http import require_GET, require_POST

from apps.kern.seiten import blaettern
from apps.stammdaten.models import Artikel, Kunde
from apps.verkauf.views import dezimal, mit_mandant

from . import services
from .models import KV_STEUER, Freigabe, Reparatur, ReparaturFoto, ReparaturPosition, Status
from .pdf import schein_pdf


def zahl(text, standard=None):
    """Deutsche Eingabe: „1.200,50“, „1200,5“, „12.50“. „1.200“ wäre 1200 oder 1,2 – abgelehnt statt geraten."""
    text = (text or "").strip()
    if re.fullmatch(r"-?[1-9]\d{0,2}\.\d{3}", text):
        raise ValueError(f"„{text}“ ist mehrdeutig (Tausenderpunkt oder Komma?) – bitte ohne Punkt bzw. mit Komma eingeben.")
    return dezimal(text, standard)


def holen(request, reparatur_id):
    return get_object_or_404(Reparatur.objects.select_related("kunde", "mandant", "rechnung"), pk=reparatur_id,
                             mandant=request.mandant)


@mit_mandant
def liste(request):
    status = request.GET.get("status", "offen")
    q = request.GET.get("q", "").strip()
    reparaturen = Reparatur.objects.filter(mandant=request.mandant).select_related("kunde")
    if status == "offen":
        reparaturen = reparaturen.exclude(status__in=[Status.ABGEHOLT, Status.STORNIERT])
    elif status in Status.values:
        reparaturen = reparaturen.filter(status=status)
    for wort in q.split():
        reparaturen = reparaturen.filter(Q(nummer__icontains=wort) | Q(geraet__icontains=wort) | Q(seriennummer__icontains=wort)
                                         | Q(kunde__name1__icontains=wort) | Q(kunde__nummer__icontains=wort))
    seite, parameter = blaettern(request, reparaturen)
    return render(request, "werkstatt/liste.html", {
        "reparaturen": seite, "seite": seite, "parameter": parameter, "status": status, "q": q, "stati": Status.choices})


@mit_mandant
def annahme(request):
    kunde_id = request.GET.get("kunde", "")
    kunde = Kunde.objects.filter(pk=kunde_id if kunde_id.isdigit() else None).first()
    if request.method == "POST":
        eingabe = request.POST.get("kundennummer", "").strip()
        kunde = Kunde.objects.filter(nummer=eingabe).first() if eingabe else None
        treffer = []
        if kunde is None and eingabe:  # keine Nummer: wie die Kundensuche, eindeutiger Treffer wird übernommen
            from apps.verkauf.views import kunden_suchen
            treffer = list(kunden_suchen(eingabe)[:2])
            kunde = treffer[0] if len(treffer) == 1 else None
        if kunde is None:
            messages.error(request, "Mehrere Kunden passen zum Suchbegriff. Bitte aus der Liste wählen." if len(treffer) > 1
                           else "Kunde nicht gefunden.")
        elif not request.POST.get("geraet", "").strip() or not request.POST.get("fehler", "").strip():
            messages.error(request, "Gerät und Fehlerbeschreibung sind Pflicht.")
        else:
            artikel = Artikel.objects.filter(nummer__iexact=request.POST.get("artikel", "").strip()).first()
            reparatur = services.annehmen(
                request.mandant, kunde, request.POST["geraet"].strip(), request.POST["fehler"].strip(),
                request.POST.get("seriennummer", "").strip(), request.POST.get("zubehoer", "").strip(), artikel,
                bool(request.POST.get("garantie")), request.user)
            _, fehler = services.fotos_speichern(reparatur, request.FILES.getlist("fotos"), request.user)
            for text in fehler:  # der Auftrag steht schon; das Foto lässt sich auf der Detailseite neu hochladen
                messages.warning(request, text)
            meldung = (services.statusmail(reparatur, request.user, request.build_absolute_uri)
                       if request.POST.get("mail") else None)
            messages.success(request, f"{reparatur.nummer} angenommen. {meldung or ''}")
            return redirect("werkstatt:detail", reparatur_id=reparatur.pk)
    return render(request, "werkstatt/annahme.html", {"kunde": kunde, "post": request.POST})


def detail_seite(request, reparatur, **mehr):
    return render(request, "werkstatt/detail.html", {
        "r": reparatur, "positionen": reparatur.positionen.select_related("artikel"), "stati": Status.choices,
        "netto": reparatur.summe_netto, "rma": reparatur.rmas.first(), "fotos": reparatur.fotos.all(),
        "freigaben": Freigabe.choices, "kv_steuer": KV_STEUER, "statuslink": services.statuslink(reparatur, request.build_absolute_uri), **mehr})


@mit_mandant
def detail(request, reparatur_id):
    return detail_seite(request, holen(request, reparatur_id))


def schutz(view):
    def umhuellt(request, *args, **kwargs):
        try:
            return view(request, *args, **kwargs)
        except ValueError as fehler:
            messages.error(request, str(fehler))
        return redirect("werkstatt:detail", reparatur_id=kwargs["reparatur_id"])
    umhuellt.__name__ = view.__name__
    return umhuellt


@mit_mandant
@require_POST
@schutz
def status(request, reparatur_id):
    reparatur = holen(request, reparatur_id)
    try:
        meldung = services.status_setzen(reparatur, request.POST.get("status"), request.user, mail=bool(request.POST.get("mail")),
                                         ohne_berechnung=bool(request.POST.get("ohne_berechnung")),
                                         absolut=request.build_absolute_uri)
    except services.OhneBerechnungRueckfrage as rueckfrage:  # zweiter Schritt: Bestätigung im Formular
        return detail_seite(request, reparatur, rueckfrage=str(rueckfrage), rueckfrage_mail=bool(request.POST.get("mail")))
    messages.success(request, f"Status: {reparatur.get_status_display()}. {meldung or ''}")
    return redirect("werkstatt:detail", reparatur_id=reparatur.pk)


@mit_mandant
@require_POST
@schutz
def position(request, reparatur_id):
    reparatur = holen(request, reparatur_id)
    art = request.POST.get("art", ReparaturPosition.TEIL)
    artikel = None
    nummer = request.POST.get("artikel", "").strip()
    if nummer:
        artikel = Artikel.objects.filter(nummer__iexact=nummer).select_related("steuersatz").first()
        if artikel is None:
            raise ValueError(f"Artikel '{nummer}' nicht gefunden.")
    bezeichnung = request.POST.get("bezeichnung", "").strip() or (artikel.bezeichnung if artikel else "")
    if not bezeichnung:
        raise ValueError("Bezeichnung fehlt.")
    preis = zahl(request.POST.get("preis"))
    if preis is None and artikel:
        from apps.stammdaten.preise import verkaufspreis
        preis = verkaufspreis(artikel, reparatur.kunde)[0]
    if preis is None:
        raise ValueError("Preis fehlt.")
    services.position_hinzufuegen(reparatur, art, bezeichnung, zahl(request.POST.get("menge"), Decimal("1")), preis, artikel)
    return redirect("werkstatt:detail", reparatur_id=reparatur.pk)


@mit_mandant
@require_POST
@schutz
def position_loeschen(request, reparatur_id, position_id):
    reparatur = holen(request, reparatur_id)
    if reparatur.rechnung_id or reparatur.teile_gebucht:
        raise ValueError("Es gibt bereits eine Rechnung bzw. gebuchte Teile; Positionen sind gesperrt.")
    get_object_or_404(ReparaturPosition, pk=position_id, reparatur=reparatur).delete()
    return redirect("werkstatt:detail", reparatur_id=reparatur.pk)


@mit_mandant
@require_POST
@schutz
def rechnung(request, reparatur_id):
    reparatur = holen(request, reparatur_id)
    beleg = services.rechnung_erzeugen(reparatur, request.user)
    messages.success(request, "Rechnung angelegt (nicht abgeschlossen) – prüfen und abschließen.")
    return redirect("verkauf:beleg", beleg_id=beleg.pk)


@mit_mandant
@require_POST
@schutz
def garantie_buchen(request, reparatur_id):
    reparatur = holen(request, reparatur_id)
    anzahl = services.garantieteile_buchen(reparatur, request.user)
    messages.success(request, f"{anzahl} Teil(e) als Werkstattverbrauch abgebucht.")
    return redirect("werkstatt:detail", reparatur_id=reparatur.pk)


@mit_mandant
@require_POST
def notiz(request, reparatur_id):
    reparatur = holen(request, reparatur_id)
    reparatur.interne_notiz = request.POST.get("interne_notiz", "")
    reparatur.garantie = bool(request.POST.get("garantie")) if not (reparatur.rechnung_id or reparatur.teile_gebucht) else reparatur.garantie
    reparatur.seriennummer = request.POST.get("seriennummer", reparatur.seriennummer).strip()
    reparatur.save()
    messages.success(request, "Gespeichert.")
    return redirect("werkstatt:detail", reparatur_id=reparatur.pk)


def tag(text):
    text = (text or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise ValueError(f"Ungültiges Datum: {text}")


@mit_mandant
@require_POST
@schutz
def kostenvoranschlag(request, reparatur_id):
    reparatur = holen(request, reparatur_id)
    services.kostenvoranschlag_speichern(
        reparatur, zahl(request.POST.get("kv_betrag")), tag(request.POST.get("kv_datum")), request.POST.get("kv_freigabe", ""),
        tag(request.POST.get("kv_freigabe_am")), request.POST.get("kv_notiz", ""))
    messages.success(request, "Kostenvoranschlag gespeichert.")
    return redirect("werkstatt:detail", reparatur_id=reparatur.pk)


@mit_mandant
@require_POST
@schutz
def fotos(request, reparatur_id):
    reparatur = holen(request, reparatur_id)
    dateien = request.FILES.getlist("fotos")
    if not dateien:
        raise ValueError("Bitte zuerst ein Foto wählen.")
    anzahl, fehler = services.fotos_speichern(reparatur, dateien, request.user)
    for text in fehler:
        messages.error(request, text)
    if anzahl:
        messages.success(request, f"{anzahl} Foto(s) gespeichert.")
    return redirect("werkstatt:detail", reparatur_id=reparatur.pk)


@mit_mandant
@require_GET
def foto(request, reparatur_id, foto_id, vorschau=False):
    """Fotos liegen außerhalb der Medien und werden nur hier, angemeldet und je Mandant, ausgeliefert."""
    eintrag = get_object_or_404(ReparaturFoto, pk=foto_id, reparatur=holen(request, reparatur_id))
    try:
        datei = (eintrag.vorschau if vorschau else eintrag.bild).open("rb")
    except (OSError, ValueError):
        raise Http404("Foto nicht gefunden.")
    antwort = FileResponse(datei, content_type="image/jpeg")
    antwort["Cache-Control"] = "private, max-age=3600"
    return antwort


@mit_mandant
@require_POST
@schutz
def foto_loeschen(request, reparatur_id, foto_id):
    reparatur = holen(request, reparatur_id)
    services.foto_loeschen(get_object_or_404(ReparaturFoto, pk=foto_id, reparatur=reparatur))
    messages.success(request, "Foto gelöscht.")
    return redirect("werkstatt:detail", reparatur_id=reparatur.pk)


# Statusseite: Wortlaut für den Kunden (ohne interne Begriffe) und Schritt der Fortschrittsanzeige (1–3, 0 = keine)
KUNDENSTATUS = {
    Status.ANGENOMMEN: ("Angenommen", 1),
    Status.IN_REPARATUR: ("In Reparatur", 2),
    Status.WARTET: ("Wartet auf Teile oder Rückmeldung", 2),
    Status.RMA: ("Beim Hersteller bzw. Lieferanten in Bearbeitung", 2),
    Status.FERTIG: ("Fertig – abholbereit", 3),
    Status.ABGEHOLT: ("Abgeholt bzw. ausgeliefert", 3),
    Status.STORNIERT: ("Storniert", 0),
}
SCHRITTE = ("Angenommen", "In Reparatur", "Fertig / abholbereit")


@require_GET
def kundenstatus(request, token):
    """Öffentlich, ohne Anmeldung (Entscheidung „Nur Status, keine Freigabe“). In die Vorlage gehen bewusst nur die
    einzelnen Werte unten – nie der Auftrag selbst – und kein request (keine Menü- und Mandantendaten)."""
    r = get_object_or_404(Reparatur.objects.select_related("mandant"), status_token=token)
    m = r.mandant
    text, schritt = KUNDENSTATUS[r.status]
    antwort = HttpResponse(render_to_string("werkstatt/kundenstatus.html", {
        "firma": m.firmenname, "logo": m.logo.url if m.logo else "", "telefon": m.telefon,
        "telefon_link": re.sub(r"[^0-9+]", "", m.telefon),
        "farbe": m.farbe if re.fullmatch(r"#[0-9a-fA-F]{6}", m.farbe) else "#1d4ed8",
        "nummer": r.nummer, "geraet": r.geraet, "status": text, "datum": r.status_datum,
        "schritte": [(name, i <= schritt, i == schritt) for i, name in enumerate(SCHRITTE, 1)] if schritt else []}))
    antwort["X-Robots-Tag"] = "noindex, nofollow"
    antwort["Cache-Control"] = "no-store"
    antwort["Referrer-Policy"] = "no-referrer"
    return antwort


@mit_mandant
def schein(request, reparatur_id, art):
    reparatur = holen(request, reparatur_id)
    antwort = HttpResponse(schein_pdf(reparatur, abholung=art == "abhol"), content_type="application/pdf")
    antwort["Content-Disposition"] = f'inline; filename="{reparatur.nummer}-{art}.pdf"'
    return antwort


@mit_mandant
def reklamation(request, beleg_id):
    """Kunde reklamiert ein Gerät: aus einer Rechnung oder einem Lieferschein einen Werkstattauftrag anlegen.
    Seriennummer, Artikel und Garantie (Belegdatum + Garantiemonate des Artikels, sonst 24 Monate) werden vorbelegt."""
    from apps.verkauf.models import Beleg, Belegart
    beleg = get_object_or_404(Beleg.objects.select_related("kunde"), pk=beleg_id, mandant=request.mandant,
                              art__in=[Belegart.RECHNUNG, Belegart.LIEFERSCHEIN])
    if beleg.vorlaeufig:
        messages.error(request, "Ein Werkstattauftrag aus dem Beleg geht erst nach „Speichern: abschließen & Nummer vergeben“.")
        return redirect("verkauf:beleg", beleg_id=beleg.pk)
    heute = date.today()
    zeilen = []
    for p in beleg.positionen.filter(artikel__isnull=False).exclude(artikel__typ__in=["L", "G"]).select_related("artikel"):
        monate = p.artikel.garantie_monate or 24
        jahr, monat = divmod(beleg.belegdatum.month - 1 + monate, 12)
        try:
            ende = beleg.belegdatum.replace(year=beleg.belegdatum.year + jahr, month=monat + 1)
        except ValueError:  # 29.02. → 28.02.
            ende = beleg.belegdatum.replace(year=beleg.belegdatum.year + jahr, month=monat + 1, day=28)
        zeilen.append({"position": p, "seriennummern": ", ".join(sn.nummer for sn in p.seriennummern.all()),
                       "garantie_bis": ende, "in_garantie": ende >= heute})
    if request.method == "POST":
        try:
            position = next(z for z in zeilen if str(z["position"].pk) == request.POST.get("position"))
        except StopIteration:
            messages.error(request, "Bitte das reklamierte Gerät wählen.")
            return render(request, "werkstatt/reklamation.html", {"beleg": beleg, "zeilen": zeilen})
        if not request.POST.get("fehler", "").strip():
            messages.error(request, "Bitte beschreiben, was defekt ist.")
            return render(request, "werkstatt/reklamation.html", {"beleg": beleg, "zeilen": zeilen})
        p = position["position"]
        reparatur = services.annehmen(
            request.mandant, beleg.kunde, p.bezeichnung[:200], request.POST["fehler"].strip(),
            request.POST.get("seriennummer", "").strip(), "", p.artikel, bool(request.POST.get("garantie")), request.user)
        reparatur.interne_notiz = f"Reklamation zu {beleg} vom {beleg.belegdatum:%d.%m.%Y} (Garantie bis {position['garantie_bis']:%d.%m.%Y})"
        reparatur.save()
        messages.success(request, f"Werkstattauftrag {reparatur.nummer} zur Reklamation angelegt.")
        return redirect("werkstatt:detail", reparatur_id=reparatur.pk)
    return render(request, "werkstatt/reklamation.html", {"beleg": beleg, "zeilen": zeilen})
