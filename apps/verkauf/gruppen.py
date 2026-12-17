"""Unterpositionen eines Gruppenartikels (Typ G) im Beleg – auch für Komplettsysteme, deren Komponenten Preislistenartikel (P) sind."""
from decimal import Decimal


def unterpositionen_anlegen(kopf, artikel, kunde, mit_preis=True, steuer=None, tausch=None) -> Decimal:
    """Legt je Komponente eine Unterposition unter kopf an (Menge = Kopfmenge × Komponentenmenge).
    mit_preis=False: Einzelpreis 0 (Shop: der Preis steht am Kopf). steuer: fester Satz für alle Unterpositionen
    (sonst der des Komponentenartikels bzw. bei P der des Kopfs). Rückgabe: Summe der Stückpreise je Gruppe.
    tausch: {Komponenten-ID: Preislistenartikel oder Artikel} – z. B. das im Shop gewählte Gehäuse statt des Standards."""
    from apps.stammdaten.models import Preislistenartikel
    from apps.stammdaten.preise import preislistenpreis

    from .models import Position
    from .views import vorschlag_preis
    summe = Decimal("0")
    tausch = tausch or {}
    for k in artikel.komponenten.select_related("komponente__steuersatz", "preislistenartikel__artikel__steuersatz"):
        ersatz = tausch.get(k.pk)
        if isinstance(ersatz, Preislistenartikel):
            k.komponente, k.preislistenartikel = None, ersatz
            k.komponente_id, k.preislistenartikel_id = None, ersatz.pk
        elif ersatz is not None:
            k.komponente, k.preislistenartikel = ersatz, None
            k.komponente_id, k.preislistenartikel_id = ersatz.pk, None
        if k.preislistenartikel_id and k.preislistenartikel.artikel_id:  # inzwischen eingegangen: eigener Artikel (wie beim Katalog)
            a = k.preislistenartikel.artikel
            einzel = (vorschlag_preis(a, kunde) or Decimal("0")) if mit_preis else Decimal("0")
            Position.objects.create(beleg=kopf.beleg, gruppe=kopf, typ=a.typ, artikel=a, bezeichnung=a.bezeichnung,
                                    menge=kopf.menge * k.menge, einzelpreis=einzel, preiseinheit=a.preiseinheit,
                                    steuer_prozent=steuer if steuer is not None else a.steuersatz.prozent)
            summe += einzel * k.menge / a.preiseinheit
            continue
        if k.preislistenartikel_id:
            p = k.preislistenartikel
            einzel = (preislistenpreis(p, kunde) or Decimal("0")) if mit_preis else Decimal("0")
            Position.objects.create(beleg=kopf.beleg, gruppe=kopf, typ="P", preisliste_artikel=p, bezeichnung=p.bezeichnung[:255],
                                    menge=kopf.menge * k.menge, einzelpreis=einzel,
                                    steuer_prozent=steuer if steuer is not None else kopf.steuer_prozent)
            summe += einzel * k.menge
            continue
        a = k.komponente
        einzel = (vorschlag_preis(a, kunde) or Decimal("0")) if mit_preis else Decimal("0")
        Position.objects.create(beleg=kopf.beleg, gruppe=kopf, typ=a.typ, artikel=a, bezeichnung=a.bezeichnung,
                                menge=kopf.menge * k.menge, einzelpreis=einzel, preiseinheit=a.preiseinheit,
                                steuer_prozent=steuer if steuer is not None else a.steuersatz.prozent)
        summe += einzel * k.menge / a.preiseinheit  # Komponente mit Preiseinheit n: Preis gilt je n Stück
    return summe
