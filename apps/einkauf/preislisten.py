"""Preislistenimport der Lieferanten (Pflichtenheft Abschnitt 7): CSV/TXT, Excel, XML; Upload, FTP, SFTP oder URL."""
import csv
import ftplib
import io
import math
import os
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.stammdaten.models import Artikel, ArtikelLieferant, GruppenKomponente, Preislistenartikel

from apps.verkauf.bildanhang import bild_festhalten

from .services import passender_artikel
from .models import BestellPosition, BestellStatus, Dateityp, Preislistenimport, Preislistenprofil, Preispruefung, Quelle

FELDER = ("bestellnummer", "herstellernummer", "ean", "bezeichnung", "hersteller", "kategorie", "ek",
          "bestand", "lieferzeit", "gewicht", "laenge", "breite", "hoehe")

# Maßfelder: Feld der Zeile -> (Feld an Preislistenartikel/Artikel, Basiseinheit, Nachkommastellen, Umrechnung auf die Basiseinheit)
MASSFELDER = {
    "gewicht": ("gewicht_kg", "kg", Decimal("0.001"), {"kg": Decimal(1), "g": Decimal("0.001")}),
    "laenge": ("laenge_cm", "cm", Decimal("0.01"), {"cm": Decimal(1), "mm": Decimal("0.1"), "m": Decimal(100)}),
    "breite": ("breite_cm", "cm", Decimal("0.01"), {"cm": Decimal(1), "mm": Decimal("0.1"), "m": Decimal(100)}),
    "hoehe": ("hoehe_cm", "cm", Decimal("0.01"), {"cm": Decimal(1), "mm": Decimal("0.1"), "m": Decimal(100)}),
}
MASS_ATTRIBUTE = tuple(v[0] for v in MASSFELDER.values())


class PreislistenFehler(Exception):
    pass


# ---- Abruf ------------------------------------------------------------------------------------------

def passwort(profil) -> str:
    return os.environ.get(profil.passwort_variable, "")


def abrufen(profil):
    """Holt die Datei vom FTP-/SFTP-Server bzw. der URL; das Passwort steht in der .env (PREISLISTE_PW_<ID>)."""
    if profil.quelle == Quelle.FTP:
        puffer = io.BytesIO()
        try:
            with ftplib.FTP(timeout=60) as ftp:
                ftp.connect(profil.adresse, profil.port or 21)
                ftp.login(profil.benutzer or "anonymous", passwort(profil))
                ftp.retrbinary(f"RETR {profil.pfad}", puffer.write)
        except (ftplib.all_errors, OSError) as fehler:
            raise PreislistenFehler(f"FTP-Abruf fehlgeschlagen: {fehler}")
        return os.path.basename(profil.pfad), puffer.getvalue()
    if profil.quelle == Quelle.SFTP:
        try:
            import paramiko
            transport = paramiko.Transport((profil.adresse, profil.port or 22))
            transport.connect(username=profil.benutzer, password=passwort(profil))
            sftp = paramiko.SFTPClient.from_transport(transport)
            with sftp.open(profil.pfad, "rb") as datei:
                inhalt = datei.read()
            sftp.close()
            transport.close()
        except Exception as fehler:
            raise PreislistenFehler(f"SFTP-Abruf fehlgeschlagen: {fehler}")
        return os.path.basename(profil.pfad), inhalt
    if profil.quelle == Quelle.URL:
        url = profil.url_adresse
        if not url.lower().startswith(("http://", "https://")):
            raise PreislistenFehler("Bitte die vollständige Adresse (https://…) im Feld „FTP-Server bzw. URL“ eintragen.")
        try:
            anfrage = urllib.request.Request(url)
            if profil.benutzer:
                if not passwort(profil):
                    raise PreislistenFehler(f"Das Passwort fehlt: {profil.passwort_variable} in der .env eintragen "
                                            "und den Dienst neu starten.")
                import base64
                anfrage.add_header("Authorization", "Basic " + base64.b64encode(
                    f"{profil.benutzer}:{passwort(profil)}".encode()).decode())
            with urllib.request.urlopen(anfrage, timeout=300) as antwort:
                return os.path.basename(url.split("?")[0].rstrip("/")) or "preisliste.csv", antwort.read()
        except PreislistenFehler:
            raise
        except urllib.error.HTTPError as fehler:
            hinweis = " – Benutzer oder Passwort prüfen." if fehler.code in (401, 403) else ""
            raise PreislistenFehler(f"Download fehlgeschlagen: Der Server antwortet mit {fehler.code} {fehler.reason}{hinweis}")
        except Exception as fehler:
            raise PreislistenFehler(f"Download fehlgeschlagen: {fehler}")
    raise PreislistenFehler("Dieses Profil wird per Datei-Upload gefüllt.")


# ---- Lesen ------------------------------------------------------------------------------------------

def spaltenindex(kopf, angabe: str, name: str):
    angabe = (angabe or "").strip()
    if not angabe:
        return None
    if angabe.isdigit():
        return int(angabe) - 1
    for i, k in enumerate(kopf or []):
        if str(k).strip().lower() == angabe.lower():
            return i
    raise PreislistenFehler(f"Spalte '{angabe}' ({name}) nicht in der Datei gefunden.")


def tabelle(profil, inhalt: bytes) -> list:
    """Zeilen als Listen (CSV, Excel)."""
    if profil.dateityp == Dateityp.CSV:
        try:
            text = inhalt.decode(profil.zeichensatz).lstrip("﻿")  # Byte-Order-Mark am Dateianfang ignorieren
        except UnicodeDecodeError:
            raise PreislistenFehler(f"Die Datei lässt sich nicht als {profil.zeichensatz} lesen (Zeichensatz im Profil prüfen).")
        trenner = "\t" if profil.trennzeichen in ("\\t", "tab", "TAB") else (profil.trennzeichen or ";")
        kwargs = {"quotechar": profil.textbegrenzer} if profil.textbegrenzer else {"quoting": csv.QUOTE_NONE}
        return [z for z in csv.reader(io.StringIO(text), delimiter=trenner, **kwargs)]
    if profil.dateityp == Dateityp.XLSX:
        from openpyxl import load_workbook
        blatt = load_workbook(io.BytesIO(inhalt), read_only=True, data_only=True).worksheets[0]
        return [["" if v is None else v for v in z] for z in blatt.iter_rows(values_only=True)]
    if profil.dateityp == Dateityp.XLS:
        import xlrd
        buch = xlrd.open_workbook(file_contents=inhalt, encoding_override="cp1252")
        blatt = buch.sheet_by_index(0)

        def zelle(wert, typ):  # Fehlerzellen, Wahrheitswerte und Daten wie bei xlsx, nicht als interne Zahl
            if typ == xlrd.XL_CELL_ERROR:
                return xlrd.biffh.error_text_from_code.get(wert, "#N/A")
            if typ == xlrd.XL_CELL_BOOLEAN:
                return bool(wert)
            if typ == xlrd.XL_CELL_DATE:
                return xlrd.xldate_as_datetime(wert, buch.datemode)
            return wert

        return [[zelle(w, t) for w, t in zip(blatt.row_values(i), blatt.row_types(i))] for i in range(blatt.nrows)]
    raise PreislistenFehler("Unbekannter Dateityp.")


def text(wert) -> str:
    if isinstance(wert, float) and math.isfinite(wert):
        return str(int(wert)) if wert == int(wert) else str(wert)
    return "" if wert is None else str(wert).strip()


def zeilen_lesen(profil, inhalt: bytes) -> list:
    """Liste von (zeilennummer, {feld: text}) gemäß Feldzuordnung."""
    zuordnung = {f: getattr(profil, f"sp_{f}") for f in FELDER}
    ergebnis = []
    if profil.dateityp == Dateityp.XML:
        if not profil.xml_satz:
            raise PreislistenFehler("Für XML bitte das Element je Artikel im Profil angeben.")
        try:
            wurzel = ET.fromstring(inhalt)
        except ET.ParseError as fehler:
            raise PreislistenFehler(f"XML nicht lesbar: {fehler}")
        for nr, satz in enumerate((e for e in wurzel.iter() if e.tag.rsplit("}", 1)[-1] == profil.xml_satz), start=1):
            werte = {k.rsplit("}", 1)[-1]: (v or "") for k, v in satz.attrib.items()}
            werte.update({c.tag.rsplit("}", 1)[-1]: (c.text or "").strip() for c in satz})
            ergebnis.append((nr, {f: text(werte.get(a, "")) for f, a in zuordnung.items() if a}))
        return ergebnis
    zeilen = tabelle(profil, inhalt)
    kopf = zeilen[0] if profil.kopfzeile and zeilen else None
    index = {f: spaltenindex(kopf, a, f) for f, a in zuordnung.items()}
    if index["bestellnummer"] is None or index["ek"] is None:
        raise PreislistenFehler("Bestellnummer und EK müssen zugeordnet sein.")
    for nr, z in enumerate(zeilen, start=1):
        if nr < max(profil.erste_datenzeile, 2 if profil.kopfzeile else 1) or not any(text(c) for c in z):
            continue
        ergebnis.append((nr, {f: text(z[i]) if i is not None and i < len(z) else "" for f, i in index.items()}))
    return ergebnis


def zahl(wert: str, dezimal: str) -> Decimal:
    """Preis aus der Liste lesen. Das Trennzeichen aus dem Profil entscheidet nur, wo die Schreibweise mehrdeutig ist:
    „12,50“ ist immer 12,50 € (auch im Punkt-Profil, sonst würde daraus 1250 und der Preis landete in der Preisprüfung),
    „1.234,50“ und „1,234.50“ werden am letzten Trennzeichen erkannt; nur „1,234“ (genau drei Stellen) folgt dem Profil."""
    t = wert.replace("€", "").replace("EUR", "").replace(" ", "").replace("\xa0", "").replace("'", "")
    komma, punkt = t.count(","), t.count(".")
    if komma and punkt:  # das hintere Zeichen trennt die Nachkommastellen
        t = t.replace(".", "").replace(",", ".") if t.rfind(",") > t.rfind(".") else t.replace(",", "")
    elif komma > 1:  # 1,234,567
        t = t.replace(",", "")
    elif komma == 1:
        tausender = dezimal == "." and len(t.split(",")[1]) == 3 and t.split(",")[0].lstrip("-").isdigit()
        t = t.replace(",", "") if tausender else t.replace(",", ".")
    elif punkt > 1:  # 1.234.567
        t = t.replace(".", "")
    try:
        return Decimal(t)
    except InvalidOperation:
        raise ValueError(f"Zahl nicht lesbar: '{wert}'")


def mass(wert: str, feld: str, dezimal: str):
    """Maß bzw. Gewicht aus dem Text der Preisliste in kg bzw. cm; die Einheit im Text wird erkannt (z. B. „450 g“, „120 mm“,
    „0,3 m“), ohne Einheit gilt kg bzw. cm. Leer, unlesbar, 0 oder zu groß: None (Maße sind optional und dürfen den Preis nicht
    blockieren)."""
    import re
    wert = (wert or "").strip()
    if not wert:
        return None
    treffer = re.fullmatch(r"([0-9.,\s\xa0]+?)\s*([a-zA-Z]*)\.?", wert)
    if not treffer:
        return None
    einheit = treffer.group(2).lower()
    _attr, _basis, stelle, faktoren = MASSFELDER[feld]
    if einheit and einheit not in faktoren:
        return None
    try:
        zahlenwert = zahl(treffer.group(1), dezimal) * faktoren.get(einheit or _basis)
        zahlenwert = zahlenwert.quantize(stelle)
    except (ValueError, ArithmeticError):
        return None
    return zahlenwert if 0 < zahlenwert < 1000000 else None  # passt in die Datenbankfelder (6 Vorkommastellen)


# ---- Import -----------------------------------------------------------------------------------------

def artikel_finden(zeile: dict):
    """Eigener Artikel (Typ A/L/G) zur Zeile: Herstellernummer maßgebend (siehe services.passender_artikel), ersatzweise
    allein über die EAN."""
    if zeile.get("herstellernummer"):
        hnr = zeile["herstellernummer"].strip()
        kandidaten = list(Artikel.objects.filter(herstellernummer__iexact=hnr).order_by("pk").values_list("pk", "ean", "hersteller__name"))
        treffer = passender_artikel(hnr, zeile.get("hersteller", ""), zeile.get("ean", ""), kandidaten)
        if treffer:
            return Artikel.objects.get(pk=treffer)
    if zeile.get("ean"):
        return Artikel.objects.filter(ean=zeile["ean"]).first()
    return None


def artikel_zuordnen(hnr: str, hersteller: str, ean: str, nach_hnr: dict, nach_ean: dict):
    """Artikel-ID zu einer Preislistenzeile aus den vorberechneten Verzeichnissen (siehe _importieren) oder None."""
    if hnr:
        treffer = passender_artikel(hnr, hersteller, ean, nach_hnr.get(hnr.lower(), ()))
        if treffer:
            return treffer
    return nach_ean.get(ean) if ean else None


def vorschau(profil, inhalt: bytes, anzahl: int = 15) -> dict:
    """Erste Zeilen mit Zuordnung und Abgleichergebnis anzeigen, ohne etwas zu speichern."""
    zeilen = zeilen_lesen(profil, inhalt)
    zeilen_vorschau = []
    for nr, z in zeilen[:anzahl]:
        bekannt = Preislistenartikel.objects.filter(lieferant=profil.lieferant, bestellnummer=z.get("bestellnummer", "")).first()
        artikel = artikel_finden(z)
        try:
            ek = zahl(z.get("ek", ""), profil.dezimaltrennzeichen)
        except ValueError as fehler:
            ek = str(fehler)
        if bekannt:
            ergebnis = "in der Preisliste vorhanden – wird aktualisiert"
        elif artikel or profil.neue_artikel:
            ergebnis = "neu in der Preisliste"
        else:
            ergebnis = "wird übersprungen (kein eigener Artikel)"
        zeilen_vorschau.append({"nr": nr, "daten": z, "ek": ek, "artikel": artikel, "ergebnis": ergebnis})
    veraltet = 0
    if profil.entfernen_veraltete and profil.lieferant_id:
        in_datei = {z.get("bestellnummer", "").strip() for _, z in zeilen}
        veraltet = Preislistenartikel.objects.filter(lieferant=profil.lieferant).exclude(bestellnummer__in=in_datei).count() \
            if len(in_datei) < 5000 else sum(1 for bn in Preislistenartikel.objects.filter(lieferant=profil.lieferant)
                                             .values_list("bestellnummer", flat=True) if bn not in in_datei)
    return {"gesamt": len(zeilen), "zeilen": zeilen_vorschau, "veraltet": veraltet}


SPERRE_STUNDEN = 3  # ein abgestürzter Lauf blockiert das Profil nicht länger als so lange


def sperre_holen(profil) -> None:
    """Verhindert, dass dieselbe Preisliste zweimal gleichzeitig importiert wird (Cron und Handstart)."""
    jetzt = timezone.now()
    erfolgt = Preislistenprofil.objects.filter(pk=profil.pk).filter(
        Q(laeuft_seit__isnull=True) | Q(laeuft_seit__lt=jetzt - timedelta(hours=SPERRE_STUNDEN))).update(laeuft_seit=jetzt)
    if not erfolgt:
        raise PreislistenFehler("Für diese Preisliste läuft bereits ein Import – bitte warten, bis er fertig ist.")


def sperre_freigeben(profil) -> None:
    Preislistenprofil.objects.filter(pk=profil.pk).update(laeuft_seit=None)


def importieren(profil, inhalt: bytes, dateiname: str = "", benutzer=None, schutz=True) -> Preislistenimport:
    """Liest die Preisliste in die Tabelle der Preislistenartikel ein. Bestehende Zeilen werden einmal in den Speicher geladen;
    geschrieben wird nur, was neu ist oder sich ändert (in Blöcken). Passt eine Zeile zu einem eigenen Artikel
    (Herstellernummer, ersatzweise EAN), wird sie mit ihm verknüpft und der Lieferantenpreis am Artikel mitgeführt.
    Schutz (Issue 12): ein auffälliger Import wird zurückgehalten (Quarantäne), einzelne Preise mit großer Abweichung kommen
    in die Prüfliste. schutz=False nur für die Freigabe eines zurückgehaltenen Imports."""
    zeilen = zeilen_lesen(profil, inhalt)  # Formatfehler vor dem Sperren melden
    sperre_holen(profil)
    try:
        with transaction.atomic():  # ein Abbruch mitten im Lauf lässt keine halb eingelesene Preisliste zurück
            return _importieren(profil, zeilen, dateiname, benutzer, inhalt, schutz)
    finally:
        sperre_freigeben(profil)


def freigeben(protokoll, benutzer=None) -> Preislistenimport:
    """Gibt einen zurückgehaltenen Import frei: die gespeicherte Datei wird ohne Quarantäne eingelesen (Einzelpreise
    mit großer Abweichung kommen weiterhin in die Prüfliste)."""
    if protokoll.status != "zur_pruefung" or protokoll.datei is None:
        raise ValueError("Dieser Import wartet nicht auf Freigabe.")
    inhalt = bytes(protokoll.datei)
    neu = importieren(protokoll.profil, inhalt, protokoll.dateiname, benutzer, schutz=False)
    protokoll.status, protokoll.datei = "uebernommen", None
    protokoll.meldung = f"Freigegeben: {neu.meldung}"[:300]
    protokoll.save(update_fields=["status", "datei", "meldung"])
    return neu


def verwerfen(protokoll) -> None:
    if protokoll.status != "zur_pruefung":
        raise ValueError("Dieser Import wartet nicht auf Freigabe.")
    protokoll.status, protokoll.datei = "verworfen", None
    protokoll.meldung = "Verworfen: keine Preise übernommen."
    protokoll.save(update_fields=["status", "datei", "meldung"])


def preis_uebernehmen(pruefung) -> None:
    """Übernimmt einen in der Prüfliste zurückgehaltenen Preis (Klick): Preisliste, Lieferantenpreis und Import-EK des Artikels."""
    from django.db.models import Min
    if pruefung.status != "offen":
        raise ValueError("Dieser Preis ist bereits bearbeitet.")
    jetzt = timezone.now()
    with transaction.atomic():
        Preislistenartikel.objects.filter(lieferant=pruefung.lieferant, bestellnummer=pruefung.bestellnummer).update(
            ek=pruefung.ek_neu, aktualisiert_am=jetzt)
        ArtikelLieferant.objects.filter(lieferant=pruefung.lieferant, bestellnummer=pruefung.bestellnummer).update(
            ek=pruefung.ek_neu, aktualisiert_am=jetzt)
        a = Artikel.objects.select_for_update().get(pk=pruefung.artikel_id)
        guenstigster = a.lieferanten.filter(ek__gt=0).aggregate(m=Min("ek"))["m"]
        if guenstigster is not None and a.durchschnitts_ek and a.ek_herkunft == "import":
            a.durchschnitts_ek = guenstigster
            a.save(update_fields=["durchschnitts_ek"])
        pruefung.status, pruefung.bearbeitet_am = "uebernommen", jetzt
        pruefung.save(update_fields=["status", "bearbeitet_am"])


def preis_verwerfen(pruefung) -> None:
    if pruefung.status != "offen":
        raise ValueError("Dieser Preis ist bereits bearbeitet.")
    pruefung.status, pruefung.bearbeitet_am = "verworfen", timezone.now()
    pruefung.save(update_fields=["status", "bearbeitet_am"])


def entfernen(lieferant, bestellnummern: list, ids: list) -> int:
    """Entfernt Preislistenzeilen, die der Lieferant nicht mehr führt, samt dem daran mitgeführten Lieferantenpreis am eigenen
    Artikel. Belegpositionen und Bestellungen, die darauf verweisen, behalten Text und Preis (nur der Verweis wird gelöst).
    Direkt in der Datenbank gelöscht, damit nicht je Zeile ein Protokolleintrag entsteht.
    Zeilen, die noch als Preislistenartikel (P) in einer laufenden Lieferantenbestellung oder Kundenbestellung stehen, bleiben:
    ohne den Verweis ließe sich die Ware im Wareneingang nicht mehr gegen die Bestellung buchen. Sie fallen beim nächsten
    Import weg, sobald die Bestellung geliefert oder storniert ist."""
    from apps.shop.models import KatalogArtikel
    from apps.verkauf.models import Belegart, Position
    gebraucht = set()
    for i in range(0, len(ids), 1000):
        block = ids[i:i + 1000]
        gebraucht.update(BestellPosition.objects.filter(
            preisliste_artikel_id__in=block, artikel__isnull=True,
            bestellung__status__in=[BestellStatus.ENTWURF, BestellStatus.BESTELLT, BestellStatus.TEIL],
        ).values_list("preisliste_artikel_id", flat=True))
        gebraucht.update(Position.objects.filter(
            preisliste_artikel_id__in=block, artikel__isnull=True, beleg__art=Belegart.AUFTRAG,
        ).values_list("preisliste_artikel_id", flat=True))
        # Komplettsysteme: die Komponente bleibt mit Bestand 0 stehen; das Zusammenstellen ersetzt sie bzw. nimmt ein System
        # mit festem Platz offline (sonst würde ein festes Gehäuse still getauscht). Sie fällt weg, sobald kein System sie mehr nutzt.
        gebraucht.update(GruppenKomponente.objects.filter(preislistenartikel_id__in=block).values_list("preislistenartikel_id", flat=True))
    if gebraucht:  # bleiben nur für die Bestellung stehen: ohne Bestand, damit sie nirgends mehr als lieferbar gelten (Katalog im Shop)
        Preislistenartikel.objects.filter(pk__in=gebraucht).exclude(bestand=0).update(bestand=0)
        paare = [(bn, pk) for bn, pk in zip(bestellnummern, ids) if pk not in gebraucht]
        bestellnummern, ids = [bn for bn, _ in paare], [pk for _, pk in paare]
    for i in range(0, len(ids), 1000):
        block = ids[i:i + 1000]
        bild_festhalten(Position.objects.filter(preisliste_artikel_id__in=block))
        Position.objects.filter(preisliste_artikel_id__in=block).update(preisliste_artikel=None)
        BestellPosition.objects.filter(preisliste_artikel_id__in=block).update(preisliste_artikel=None)
        KatalogArtikel.objects.filter(preislistenartikel_id__in=block).update(preislistenartikel=None)  # der Katalogabgleich schaltet ihn ab
        ArtikelLieferant.objects.filter(lieferant=lieferant, bestellnummer__in=bestellnummern[i:i + 1000])._raw_delete(using="default")
        Preislistenartikel.objects.filter(pk__in=block)._raw_delete(using="default")
    return len(ids)


def _preispaare(profil, zeilen, vorhanden, nach_hnr, nach_ean):
    """(alter EK, neuer EK) aller Zeilen, die schon einen Preis haben und zu einem eigenen Artikel gehören – Grundlage der Quarantäne."""
    paare = []
    for _nr, z in zeilen:
        try:
            alt = vorhanden.get(z.get("bestellnummer", "").strip()[:100])
            if alt is None or not alt["ek"]:
                continue
            hnr, ean = z.get("herstellernummer", "").strip(), z.get("ean", "").strip()[:14]
            artikel_id = artikel_zuordnen(hnr, z.get("hersteller", "").strip(), ean, nach_hnr, nach_ean)
            if artikel_id is None and alt["artikel_id"] is None:
                continue
            paare.append((alt["ek"], zahl(z.get("ek", ""), profil.dezimaltrennzeichen).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)))
        except (ValueError, ArithmeticError, PreislistenFehler):
            continue
    return paare


def _masse_in_artikel(artikel_masse: dict) -> None:
    """Übernimmt Maße und Gewicht in die verknüpften Lagerartikel (Typ A) – nur Felder, die dort noch leer sind;
    manuell gepflegte Werte bleiben unverändert."""
    ids = list(artikel_masse)
    for i in range(0, len(ids), 500):
        geaendert = []
        for a in Artikel.objects.filter(pk__in=ids[i:i + 500], typ="A").only("id", *MASS_ATTRIBUTE):
            leer = {f: w for f, w in artikel_masse[a.pk].items() if getattr(a, f) is None}
            if leer:
                for f, w in leer.items():
                    setattr(a, f, w)
                geaendert.append(a)
        if geaendert:
            Artikel.objects.bulk_update(geaendert, list(MASS_ATTRIBUTE), batch_size=500)


def _importieren(profil, zeilen: list, dateiname: str, benutzer, inhalt: bytes = b"", schutz: bool = False) -> Preislistenimport:
    from apps.stammdaten import ekkalk
    protokoll = Preislistenimport(profil=profil, dateiname=dateiname[:200], gelesen=len(zeilen), benutzer=benutzer)
    pruefungen = []  # (artikel_id, bestellnummer, alter EK, neuer EK): Einzelpreise mit großer Abweichung
    grenze_einzel = ekkalk.grenzen()["einzel"] if schutz else None
    fehler, jetzt, lieferant = [], timezone.now(), profil.lieferant

    # Bestehende Preislistenzeilen: Bestellnummer -> Zeilenwerte (kompakt, ohne volle Modellobjekte)
    vorhanden = {}
    for pk, bn, ek, bestand, lz, artikel_id, bez, hersteller, kat, hnr_alt, ean_alt, *masse in Preislistenartikel.objects.filter(
            lieferant=lieferant).values_list("id", "bestellnummer", "ek", "bestand", "lieferzeit_tage", "artikel_id", "bezeichnung",
                                             "hersteller", "kategorie", "herstellernummer", "ean", *MASS_ATTRIBUTE):
        vorhanden[bn] = {"id": pk, "ek": ek, "bestand": bestand, "lz": lz, "artikel_id": artikel_id, "bez": bez, "hersteller": hersteller,
                         "kat": kat, "hnr": hnr_alt, "ean": ean_alt, "masse": dict(zip(MASS_ATTRIBUTE, masse))}
    nach_hnr, nach_ean = {}, {}
    for artikel_id, hnr, ean, art_hersteller in Artikel.objects.order_by("pk").values_list("id", "herstellernummer", "ean", "hersteller__name"):
        if hnr:
            nach_hnr.setdefault(hnr.lower(), []).append((artikel_id, ean or "", art_hersteller or ""))
        if ean:
            nach_ean.setdefault(ean, artikel_id)
    lieferantenpreise = {al.bestellnummer: al for al in ArtikelLieferant.objects.filter(lieferant=lieferant)}

    if schutz and ekkalk.import_ist_auffaellig(_preispaare(profil, zeilen, vorhanden, nach_hnr, nach_ean)):
        g = ekkalk.grenzen()  # Quarantäne: nichts übernehmen, Datei für die Freigabe aufbewahren
        protokoll.status, protokoll.datei = "zur_pruefung", bytes(inhalt)
        protokoll.meldung = (f"Zur Prüfung: mehr als {g['anteil']:f} % der Artikel ändern sich um mehr als {g['aenderung']:f} % – "
                             "keine Preise übernommen. Freigeben oder verwerfen.")[:300]
        protokoll.save()
        Preislistenprofil.objects.filter(pk=profil.pk).update(letzter_lauf=jetzt)
        profil.letzter_lauf = jetzt
        return protokoll

    bisher = len(vorhanden) # Anzahl vor dem Import, Grundlage für den Schutz beim Entfernen
    gesehen = set()  # alle Bestellnummern der Datei – auch fehlerhafte Zeilen, damit nichts versehentlich verschwindet
    neue, geaenderte = {}, {}  # Bestellnummer -> Preislistenartikel (noch nicht bzw. neu zu schreiben)
    al_neu, al_geaendert = [], []
    ek_importiert = set()  # Artikel, deren Lieferanten-EK neu ist oder sich geändert hat: Herkunft wird „Import“
    artikel_masse = {}  # Artikel-ID -> {Feld: Wert} aus der Datei; füllt später nur leere Felder am Artikel

    def schreiben():
        if neue:
            Preislistenartikel.objects.bulk_create(list(neue.values()), batch_size=1000)
            neue.clear()
        if geaenderte:
            Preislistenartikel.objects.bulk_update(
                list(geaenderte.values()), ["ek", "bestand", "lieferzeit_tage", "artikel", "bezeichnung", "hersteller",
                                            "kategorie", "herstellernummer", "ean", "preisliste", "aktualisiert_am", *MASS_ATTRIBUTE], batch_size=1000)
            geaenderte.clear()
        if al_neu:
            ArtikelLieferant.objects.bulk_create(al_neu, batch_size=500)
            al_neu.clear()
        if al_geaendert:
            ArtikelLieferant.objects.bulk_update(al_geaendert, ["ek", "bestand", "lieferzeit_tage", "preisliste", "aktualisiert_am"], batch_size=500)
            al_geaendert.clear()

    for nr, z in zeilen:
        try:
            bestellnr = z.get("bestellnummer", "").strip()[:100]
            if not bestellnr:
                raise ValueError("Bestellnummer fehlt.")
            gesehen.add(bestellnr)
            ek = zahl(z.get("ek", ""), profil.dezimaltrennzeichen).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
            if ek < 0:
                raise ValueError("EK ist negativ.")
            bestand = int(zahl(z["bestand"], profil.dezimaltrennzeichen)) if z.get("bestand") else None
            lieferzeit = int(zahl(z["lieferzeit"], profil.dezimaltrennzeichen)) if z.get("lieferzeit") else None
            hnr, ean = z.get("herstellernummer", "").strip()[:100], z.get("ean", "").strip()[:14]
            bezeichnung, hersteller = z.get("bezeichnung", "").strip()[:255], z.get("hersteller", "").strip()[:150]
            kategorie = z.get("kategorie", "").strip()[:150]
            masse = {}  # nur die Maße, die die Datei für diese Zeile wirklich liefert (Einheiten werden normalisiert)
            for feld, (attribut, *_rest) in MASSFELDER.items():
                wert = mass(z.get(feld, ""), feld, profil.dezimaltrennzeichen)
                if wert is not None:
                    masse[attribut] = wert

            artikel_id = artikel_zuordnen(hnr, hersteller, ean, nach_hnr, nach_ean)
            alt = vorhanden.get(bestellnr)

            if grenze_einzel is not None and alt is not None and alt["ek"] and ek != alt["ek"]:
                abw = ekkalk.abweichung_prozent(alt["ek"], ek)
                geprueft_id = artikel_id if artikel_id is not None else alt["artikel_id"]
                if geprueft_id is not None and abw is not None and abw > grenze_einzel:
                    pruefungen.append((geprueft_id, bestellnr, alt["ek"], ek))  # Preis nicht übernehmen, alter bleibt
                    ek = alt["ek"]

            if alt is None:
                if not profil.neue_artikel and artikel_id is None:
                    protokoll.uebersprungen += 1
                    continue
                if not bezeichnung:
                    raise ValueError("Zeile ohne Bezeichnung kann nicht übernommen werden.")
                eintrag = Preislistenartikel(
                    lieferant=lieferant, bestellnummer=bestellnr, herstellernummer=hnr, ean=ean, bezeichnung=bezeichnung,
                    hersteller=hersteller, kategorie=kategorie, ek=ek, bestand=bestand,
                    lieferzeit_tage=lieferzeit, artikel_id=artikel_id, preisliste=profil.name[:150],
                    aktualisiert_am=jetzt, **masse)
                neue[bestellnr] = eintrag
                vorhanden[bestellnr] = {"id": None, "ek": ek, "bestand": bestand, "lz": lieferzeit, "artikel_id": artikel_id,
                                        "bez": bezeichnung, "hersteller": hersteller, "kat": kategorie, "hnr": hnr, "ean": ean,
                                        "objekt": eintrag,
                                        "masse": {a: masse.get(a) for a in MASS_ATTRIBUTE}}
                protokoll.neu += 1
            else:
                neu_bestand = bestand if bestand is not None else alt["bestand"]
                neu_lz = lieferzeit if lieferzeit is not None else alt["lz"]
                neu_bez = bezeichnung or alt["bez"]
                neu_artikel = artikel_id if artikel_id is not None else alt["artikel_id"]
                # Kategorie, Herstellernummer und EAN aus der Datei ersetzen die bisherigen; fehlt eine Angabe, bleibt der alte Wert
                neu_kat, neu_hnr, neu_ean = kategorie or alt["kat"], hnr or alt["hnr"], ean or alt["ean"]
                neu_masse = {**alt["masse"], **masse}  # Maße aus der Datei ersetzen die bisherigen; fehlt eine Angabe, bleibt der alte Wert
                aenderung = (alt["ek"] != ek or alt["bestand"] != neu_bestand or alt["lz"] != neu_lz or alt["bez"] != neu_bez
                             or alt["hersteller"] != (hersteller or alt["hersteller"]) or alt["artikel_id"] != neu_artikel
                             or alt["masse"] != neu_masse
                             or (alt["kat"], alt["hnr"], alt["ean"]) != (neu_kat, neu_hnr, neu_ean))
                if aenderung:
                    objekt = alt.get("objekt")
                    if objekt is not None:  # doppelte Zeile in derselben Datei: noch nicht geschriebenen Eintrag anpassen
                        objekt.ek, objekt.bestand, objekt.lieferzeit_tage, objekt.bezeichnung = ek, neu_bestand, neu_lz, neu_bez
                        objekt.artikel_id = neu_artikel
                        objekt.kategorie, objekt.herstellernummer, objekt.ean = neu_kat, neu_hnr, neu_ean
                        for feld, wert in neu_masse.items():
                            setattr(objekt, feld, wert)
                    else:
                        geaenderte[bestellnr] = Preislistenartikel(
                            id=alt["id"], lieferant=lieferant, bestellnummer=bestellnr, ek=ek, bestand=neu_bestand,
                            lieferzeit_tage=neu_lz, artikel_id=neu_artikel, bezeichnung=neu_bez,
                            hersteller=hersteller or alt["hersteller"], kategorie=neu_kat, herstellernummer=neu_hnr, ean=neu_ean,
                            preisliste=profil.name[:150], aktualisiert_am=jetzt, **neu_masse)
                    alt.update(ek=ek, bestand=neu_bestand, lz=neu_lz, bez=neu_bez, artikel_id=neu_artikel,
                               hersteller=hersteller or alt["hersteller"], kat=neu_kat, hnr=neu_hnr, ean=neu_ean, masse=neu_masse)
                    protokoll.geaendert += 1
                else:
                    protokoll.unveraendert += 1
                artikel_id = neu_artikel

            if artikel_id is not None:  # Lieferantenpreis am eigenen Artikel mitführen
                for feld, wert in masse.items():
                    artikel_masse.setdefault(artikel_id, {}).setdefault(feld, wert)  # mehrere Zeilen: der erste Wert zählt
                al = lieferantenpreise.get(bestellnr)
                if al is None:
                    al = ArtikelLieferant(artikel_id=artikel_id, lieferant=lieferant, bestellnummer=bestellnr, ek=ek, bestand=bestand,
                                          lieferzeit_tage=lieferzeit, preisliste=profil.name[:150], aktualisiert_am=jetzt)
                    lieferantenpreise[bestellnr] = al
                    al_neu.append(al)
                    ek_importiert.add(artikel_id)
                elif al.ek != ek or (bestand is not None and al.bestand != bestand) or al.artikel_id != artikel_id:
                    if al.ek != ek or al.artikel_id != artikel_id:
                        ek_importiert.add(artikel_id)
                    al.ek, al.artikel_id, al.preisliste, al.aktualisiert_am = ek, artikel_id, profil.name[:150], jetzt
                    if bestand is not None:
                        al.bestand = bestand
                    if lieferzeit is not None:
                        al.lieferzeit_tage = lieferzeit
                    if al.pk:
                        al_geaendert.append(al)
            if len(neue) >= 1000 or len(geaenderte) >= 1000:
                schreiben()
        except (ValueError, ArithmeticError, PreislistenFehler) as grund:
            protokoll.fehler += 1
            if len(fehler) < 200:
                fehler.append({"zeile": nr, "grund": str(grund), "daten": z})
    schreiben()
    _masse_in_artikel(artikel_masse)
    if ek_importiert:  # der Preisimport ist maßgebend und überschreibt den manuellen EK (README 18)
        # ein bereits übernommener Import-EK bleibt (Zeitplan „Günstigster EK“ aktualisiert ihn); alter Ø-EK aus Wareneingang
        # oder Mention weicht der Preisliste, die dann direkt gilt
        neu_import = Artikel.objects.filter(pk__in=ek_importiert, typ="A").exclude(ek_herkunft="import")
        neu_import.filter(ek_herkunft__in=["wareneingang", ""]).update(durchschnitts_ek=None)
        neu_import.update(ek_herkunft="import", ek_geaendert_am=jetzt)
    hinweis = ""
    if profil.entfernen_veraltete:
        veraltet = [bn for bn, alt in vorhanden.items() if alt["id"] is not None and bn not in gesehen]
        if veraltet and ((bisher >= 10 and len(veraltet) > bisher * 0.5) or not gesehen):
            hinweis = (f" – ACHTUNG: {len(veraltet)} von bisher {bisher} Artikeln stehen nicht mehr in der Liste und wurden "
                       "NICHT entfernt (unvollständiger Download oder falsche Datei?)")
        elif veraltet:
            protokoll.geloescht = entfernen(lieferant, veraltet, [vorhanden[bn]["id"] for bn in veraltet])
    protokoll.fehlerzeilen = fehler
    protokoll.zur_pruefung = len(pruefungen)
    if pruefungen:
        hinweis += f" · {len(pruefungen)} Preise zur Prüfung"
    protokoll.meldung = f"{protokoll.neu} neu, {protokoll.geaendert} geändert, {protokoll.unveraendert} unverändert, " \
                        f"{protokoll.uebersprungen} übersprungen, {protokoll.geloescht} entfernt, {protokoll.fehler} Fehler{hinweis}"[:300]
    protokoll.save()
    if pruefungen:
        Preispruefung.objects.bulk_create([
            Preispruefung(importlauf=protokoll, artikel_id=aid, lieferant=lieferant, bestellnummer=bn, ek_alt=alt_ek, ek_neu=neu_ek)
            for aid, bn, alt_ek, neu_ek in pruefungen], batch_size=500)
    Preislistenprofil.objects.filter(pk=profil.pk).update(letzter_lauf=jetzt)
    profil.letzter_lauf = jetzt
    from apps.stammdaten.systeme import alle_zusammenstellen
    alle_zusammenstellen()  # Komplettsysteme: Bestand und Preise haben sich geändert, ausgefallene Komponenten ersetzen
    return protokoll


ABRUF_PROTOKOLL = "wwok_preislisten_abruf.log"  # im Temp-Ordner des Servers; zeigt die Ausgabe des letzten Handabrufs


def abruf_protokoll_pfad():
    import tempfile
    return os.path.join(tempfile.gettempdir(), ABRUF_PROTOKOLL)


def abruf_starten(profil_ids=None) -> None:
    """Startet preislisten_abrufen im Hintergrund (Knopf „Jetzt abrufen“, Wunsch des Nutzers 02.12.2026): der Import großer Listen
    dauert Minuten und darf die Seite nicht blockieren. Ohne profil_ids alle aktiven Profile mit Abruf (FTP/SFTP/URL)."""
    import subprocess
    import sys

    from django.conf import settings
    befehl = [sys.executable, str(settings.BASE_DIR / "manage.py"), "preislisten_abrufen"]
    befehl += [x for pk in profil_ids for x in ("--profil", str(pk))] if profil_ids else ["--alle"]
    extra = {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
    with open(abruf_protokoll_pfad(), "w", encoding="utf-8") as ausgabe:  # der Kindprozess behält seinen eigenen Dateizeiger
        ausgabe.write(f"gestartet {timezone.localtime():%d.%m.%Y %H:%M}\n")
        ausgabe.flush()
        subprocess.Popen(befehl, cwd=str(settings.BASE_DIR), stdin=subprocess.DEVNULL, stdout=ausgabe, stderr=subprocess.STDOUT, **extra)


def abruf_protokoll() -> str:
    """Ausgabe des letzten Handabrufs (leer, wenn es keinen gab)."""
    try:
        with open(abruf_protokoll_pfad(), encoding="utf-8", errors="replace") as f:
            return f.read()[-3000:]
    except OSError:
        return ""


def faellige_profile(jetzt=None):
    jetzt = jetzt or timezone.now()
    for p in Preislistenprofil.objects.filter(aktiv=True).exclude(quelle=Quelle.UPLOAD):
        if p.faellig(jetzt):
            yield p
