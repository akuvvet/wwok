"""Seiten „Versandliste“ und „Packen“ (Fachlogik in versandliste.py)."""
import time

from django.contrib import messages
from django.http import HttpResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_POST

from apps.shop.tracking import shop_ids, tracking_melden

from . import versandliste as vl
from .models import Belegart, Versand
from .views import beleg_holen, dezimal, mit_mandant

SITZUNG = "versandliste_lauf"


def _lauf(request):
    """Der letzte Lauf dieses Mandanten aus der Sitzung, sonst None."""
    stand = request.session.get(SITZUNG)
    return stand if stand and stand.get("mandant") == request.mandant.pk else None


@mit_mandant
def versandliste(request):
    zeilen = [vl.zeile(b) for b in vl.zu_versenden(request.mandant)]
    gesendet = vl.versendet(request.mandant)
    im_shop = shop_ids(gesendet)
    for v in gesendet:
        v.mailadresse = vl.mailadresse(v.beleg)
        v.mail_offen = not v.mail_gesendet and not v.kauf_status and bool(v.sendungsnummer and v.mailadresse)
        v.aus_shop = v.pk in im_shop
    return render(request, "verkauf/versandliste.html", {
        "zeilen": zeilen, "versendet": gesendet, "produkte": Versand.PRODUKTE, "tage": vl.TAGE, "tage_versendet": vl.TAGE_VERSENDET,
        "mail_offen": sum(v.mail_offen for v in gesendet), "shop_vorhanden": bool(im_shop), "mail_max": vl.SAMMELVERSAND_MAX,
        "lauf": _lauf(request)})


def _abarbeiten(request, stand):
    vl.lauf_fortsetzen(request.mandant, stand, request.user, dezimal)
    request.session[SITZUNG] = stand
    return redirect("verkauf:versand_ergebnis")


@mit_mandant
@require_POST
def versand_etiketten(request):
    ids = [i for i in request.POST.getlist("beleg") if i.isdigit()]
    if not ids:
        messages.error(request, "Keinen Lieferschein ausgewählt.")
        return redirect("verkauf:versandliste")
    auftraege = [(int(i), request.POST.get(f"gewicht_{i}", ""), request.POST.get(f"produkt_{i}", "")) for i in dict.fromkeys(ids)]
    return _abarbeiten(request, {**vl.lauf_beginnen(auftraege, request.POST.get("mail") == "1"), "mandant": request.mandant.pk})


@mit_mandant
@require_POST
def versand_weiter(request):
    """Nächster Teil eines Laufs, der in einer Anfrage nicht fertig wurde."""
    stand = _lauf(request)
    if not stand or not stand["offen"]:
        return redirect("verkauf:versand_ergebnis")
    return _abarbeiten(request, stand)


@mit_mandant
def versand_ergebnis(request):
    stand = _lauf(request)
    if not stand:
        return redirect("verkauf:versandliste")
    fertig = [z for z in stand["zeilen"] if z["ok"]]
    return render(request, "verkauf/versand_ergebnis.html", {
        "zeilen": stand["zeilen"], "offen": len(stand["offen"]), "erzeugt": len(fertig),
        "fehler": len(stand["zeilen"]) - len(fertig), "mail_offen": sum(z["mail_offen"] for z in fertig),
        "pdf_ids": [z["versand_id"] for z in fertig]})


@mit_mandant
def versand_sammel_pdf(request):
    daten = request.POST if request.method == "POST" else request.GET  # aus der Liste per POST, aus dem Ergebnis per Link
    pdf, fehler = vl.sammel_pdf(vl.auswahl(request.mandant, daten.getlist("v")))
    if pdf is None:
        messages.error(request, "Kein Etikett zum Drucken" + (f" (nicht lesbar: {', '.join(fehler)})" if fehler else "") + ".")
        return redirect("verkauf:versandliste")
    antwort = HttpResponse(pdf, content_type="application/pdf")
    antwort["Content-Disposition"] = 'inline; filename="versandetiketten.pdf"'
    if fehler:
        messages.warning(request, f"Im Sammeldruck fehlen die Etiketten zu: {', '.join(fehler)}.")
    return antwort


@mit_mandant
@require_POST
def versand_nachholen(request):
    """Offene Versandmails senden bzw. Sendungsnummern erneut an den Shop melden."""
    versendungen = [v for v in vl.auswahl(request.mandant, request.POST.getlist("v")) if not v.kauf_status]
    if not versendungen:
        messages.error(request, "Keine Sendung ausgewählt.")
        return redirect("verkauf:versandliste")
    start, stand, gut, probleme = time.monotonic(), {"mails": 0}, 0, []
    aktion_mail = request.POST.get("aktion") == "mail"
    for i, v in enumerate(versendungen):
        if time.monotonic() - start >= vl.ZEITLIMIT:
            probleme.append(f"{len(versendungen) - i} noch nicht bearbeitet – bitte erneut ausführen")
            break
        if aktion_mail:
            meldung = vl.mail_nachholen(v.pk, request.user, stand)  # unter Sperre: zweiter Tab sendet nicht doppelt
            if meldung is None:
                continue
            ok, text = meldung
        else:
            meldung = tracking_melden(v)
            if meldung is None:
                continue
            ok, text = meldung
        if ok:
            gut += 1
        else:
            probleme.append(f"{v.beleg.nummer}: {text}")
    if gut:
        messages.success(request, f"{gut} Versandmail(s) gesendet." if aktion_mail else f"{gut} Sendungsnummer(n) an den Shop gemeldet.")
    if probleme:
        messages.warning(request, "; ".join(probleme))
    return redirect("verkauf:versandliste")


@mit_mandant
def packen(request, beleg_id):
    """Packkontrolle per Scan: nur im Browser, ohne Buchung und ohne gespeicherten Stand."""
    beleg = beleg_holen(request, beleg_id)
    if beleg.art not in (Belegart.LIEFERSCHEIN, Belegart.NACHLIEFERSCHEIN) or not beleg.abgeschlossen or beleg.vorlaeufig:
        messages.error(request, "Gepackt wird nur zu einem abgeschlossenen Lieferschein.")
        return redirect("verkauf:beleg", beleg_id=beleg.pk)
    return render(request, "verkauf/packen.html", {"beleg": beleg, "positionen": vl.packliste(beleg)})
