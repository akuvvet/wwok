"""
Shop-Anbindung (Pflichtenheft Abschnitt 13): Shopware 6, je Shop einem Mandanten zugeordnet.
Bestellimport als Beleg Bestellung, Bestands- und Preisabgleich (nur verfügbarer Bestand wird gemeldet).
"""
import re

from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone

from apps.kern.models import Mandant, Zeitstempel
from apps.stammdaten.models import Artikel, Zahlungsbedingung


class Shop(Zeitstempel):
    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT, related_name="shops")
    name = models.CharField("Name des Shops", max_length=100)
    url = models.URLField("Shop-Adresse", help_text="z. B. https://shop.okaycomputer.de (ohne /api)")
    client_id = models.CharField("Zugangs-ID (Access Key ID)", max_length=200,
                                 help_text="Shopware: Einstellungen → System → Integrationen")
    aktiv = models.BooleanField(default=True)
    bestand_puffer = models.PositiveIntegerField("Sicherheitsbestand", default=0,
                                                 help_text="Dieser Bestand wird nicht an den Shop gemeldet (Schutz vor Doppelverkauf).")
    preisstufe = models.PositiveSmallIntegerField("Preisstufe für den Shop", default=1, choices=[(1, "VK1"), (2, "VK2"), (3, "VK3")])
    preisstufe_kunden = models.PositiveSmallIntegerField(
        "Preisstufe für angemeldete Kunden", default=0, choices=[(0, "kein eigener Preis"), (1, "VK1"), (2, "VK2"), (3, "VK3")],
        help_text="Gilt für Kunden, auf die die Regel unten zutrifft; alle anderen sehen die Preisstufe für den Shop.")
    regel_kunden_id = models.CharField(
        "Regel-ID für angemeldete Kunden", max_length=64, blank=True,
        help_text="ID der Regel aus dem Rule Builder in Shopware (steht in der Adresse, wenn die Regel geöffnet ist).")
    standard_zahlungsbedingung = models.ForeignKey(Zahlungsbedingung, on_delete=models.SET_NULL, null=True, blank=True,
                                                   related_name="+", help_text="Falls die Zahlart nicht zugeordnet ist")
    zahlungszuordnung = models.JSONField(
        "Zuordnung Zahlart → Zahlungsbedingung", default=dict, blank=True,
        help_text='z. B. {"Vorkasse": 8, "PayPal": 10, "Lastschrift": 12}: Name der Zahlart im Shop → Nummer der Zahlungsbedingung')
    bewertung_link = models.URLField(
        "Bewertungslink", max_length=500, blank=True,
        help_text="z. B. Google oder Trustpilot. Mit Link bekommt der Kunde einmal je Bestellung eine Bitte um Bewertung, sobald die "
                  "Bestellung im Shop abgeschlossen, bezahlt und versandt ist; leer = keine Mail. Bewertungsanfragen gelten als Werbung: "
                  "vorher klären, ob dafür eine Einwilligung vorliegt. Text: Verwaltung → Mailvorlagen.")
    bewertung_tage = models.PositiveSmallIntegerField("Bewertungsmail: Tage nach dem Versand", default=7,
                                                      help_text="0 = sofort. Sinnvoll sind einige Tage, damit das Paket schon da ist.")
    letzter_bestellimport = models.DateTimeField(null=True, blank=True, editable=False)
    letzter_abgleich = models.DateTimeField(null=True, blank=True, editable=False)
    artikeldaten_takt = models.PositiveIntegerField(
        "Artikeldaten automatisch senden", default=0, choices=[(0, "nur per Knopf"), (10, "alle 10 Minuten"), (60, "stündlich"), (1440, "täglich")],
        help_text="Texte, Bilder und neue Artikel. Bestand und Preise laufen davon unabhängig bei jedem Abgleich.")
    verkaufskanal_id = models.CharField(
        "Verkaufskanal-ID", max_length=64, blank=True,
        help_text="Nur nötig, wenn der Shop mehrere Verkaufskanäle hat: Dort werden neue Artikel sichtbar geschaltet.")
    letzter_artikelabgleich = models.DateTimeField(null=True, blank=True, editable=False)
    katalog_takt = models.PositiveIntegerField(
        "Katalogartikel automatisch senden", default=0, choices=[(0, "nur per Knopf"), (10, "alle 10 Minuten"), (60, "stündlich"), (1440, "täglich")],
        help_text="Katalogartikel aus den Preislisten (Katalogregeln unten): neue anlegen, Bestand und Preis nachziehen, entfallene abschalten.")
    letzter_katalogabgleich = models.DateTimeField(null=True, blank=True, editable=False)
    filter_kategorien = models.ManyToManyField(
        "stammdaten.Kategorie", verbose_name="Kategorien mit Filtermerkmalen", blank=True, related_name="+",
        help_text="Artikel dieser Kategorien samt Unterkategorien (auch Katalogartikel) bekommen im Shop Eigenschaften zum Filtern: "
                  "Prozessor, Arbeitsspeicher, SSD, Grafik, Betriebssystem, Office, bei Notebooks Displaygröße. Vorgabe: Notebook und PC-Systeme.")

    class Meta:
        verbose_name = "Shop"
        verbose_name_plural = "Shops"
        ordering = ["name"]

    def __str__(self):
        return f"{self.name} ({self.mandant})"

    def clean(self):
        if self.preisstufe_kunden and not re.fullmatch(r"[0-9a-f]{32}", self.regel_kunden_id.strip()):
            raise ValidationError({"regel_kunden_id": "Für den Preis angemeldeter Kunden braucht Shopware eine Regel: 32 Zeichen, nur 0-9 und a-f."})

    @property
    def secret_variable(self) -> str:
        return f"SHOP_SECRET_{self.pk}"


class ShopBestellung(models.Model):
    """Importierte Shop-Bestellung; verhindert doppelten Import."""

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="bestellungen")
    shop_id_extern = models.CharField(max_length=64)
    bestellnummer = models.CharField("Bestellnummer im Shop", max_length=60)
    beleg = models.ForeignKey("verkauf.Beleg", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    importiert_am = models.DateTimeField(default=timezone.now)
    hinweis = models.CharField(max_length=300, blank=True)
    zahlung_gebucht = models.BooleanField(
        "Zahlung aus dem Shop gebucht", default=False,
        help_text="Die Zahlung wird genau einmal gebucht, sobald der Shop die Bestellung als bezahlt meldet.")
    im_shop_storniert_am = models.DateTimeField(
        "im Shop storniert am", null=True, blank=True,
        help_text="Nur ein Hinweis: In WaWOK wird nichts automatisch storniert.")
    status_gemeldet = models.BooleanField(
        "Status im Shop gesetzt", default=False,
        help_text="Nach dem Import setzt WaWOK die Bestellung im Shop von „Offen“ auf „In Bearbeitung“ (einmal).")
    abschluss_gemeldet = models.BooleanField(
        "Abschluss im Shop gesetzt", default=False,
        help_text="Ist die Bestellung in WaWOK vollständig berechnet (Rechnung abgeschlossen), setzt WaWOK sie im Shop auf „Abgeschlossen“ (einmal).")
    zahlung_gemeldet = models.BooleanField(
        "Zahlung an den Shop gemeldet", default=False,
        help_text="Ist die Bestellung in WaWOK vollständig bezahlt, setzt WaWOK die Zahlung im Shop auf „Bezahlt“ (einmal).")
    versand_gemeldet_am = models.DateTimeField(
        "Versand an den Shop gemeldet am", null=True, blank=True,
        help_text="Ist die Rechnung gedruckt oder gemailt, setzt WaWOK die Lieferung im Shop auf „Versandt“ (einmal).")
    tracking_offen = models.BooleanField(
        "Sendungsnummer noch zu melden", default=False,
        help_text="Die Sendungsnummer kam nicht im Shop an; der nächste Bestellabruf versucht es erneut.")
    bewertung_mail_am = models.DateTimeField("Bewertungsmail gesendet am", null=True, blank=True)
    bewertung_versuche = models.PositiveSmallIntegerField("Versuche der Bewertungsmail", default=0)

    class Meta:
        verbose_name = "Shop-Bestellung"
        verbose_name_plural = "Shop-Bestellungen"
        ordering = ["-importiert_am"]
        constraints = [models.UniqueConstraint(fields=["shop", "shop_id_extern"], name="shopbestellung_eindeutig")]

    def __str__(self):
        return f"{self.shop.name} {self.bestellnummer}"


class RechnungAusgabe(models.Model):
    """Rechnung zu einer Shop-Bestellung wurde gedruckt oder gemailt: Danach meldet WaWOK dem Shop „Versandt“ (status.py)."""

    beleg = models.OneToOneField("verkauf.Beleg", on_delete=models.CASCADE, related_name="shop_ausgabe")
    am = models.DateTimeField("zuerst gedruckt/gemailt am", default=timezone.now)

    class Meta:
        verbose_name = "ausgegebene Shop-Rechnung"
        verbose_name_plural = "ausgegebene Shop-Rechnungen"

    def __str__(self):
        return f"{self.beleg}"


class ShopArtikel(models.Model):
    """Zuordnung Artikel ↔ Produkt im Shop und zuletzt gemeldete Werte (es werden nur Änderungen gesendet)."""

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="artikel")
    artikel = models.ForeignKey(Artikel, on_delete=models.CASCADE, related_name="shop_zuordnungen")
    produkt_id = models.CharField(max_length=64)
    gemeldeter_bestand = models.IntegerField(null=True, blank=True)
    gemeldeter_preis = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    gemeldeter_kundenpreis = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    gemeldete_regel = models.CharField(max_length=64, blank=True)
    gesendet_am = models.DateTimeField(null=True, blank=True)
    daten_stand = models.CharField(max_length=64, blank=True, help_text="Prüfsumme der zuletzt gesendeten Artikeldaten")
    bild_ids = models.JSONField(default=list, blank=True, help_text="Von WaWOK gesendete Produktbilder im Shop")
    bilder_stand = models.CharField(max_length=64, blank=True, help_text="Prüfsumme der zuletzt gesendeten Bilder")
    kategorie_id = models.CharField(max_length=64, blank=True, help_text="Von WaWOK zugeordnete Kategorie im Shop")
    kategorie_ids = models.JSONField(default=list, blank=True, help_text="Alle von WaWOK zugeordneten Kategorien im Shop (Haupt- und weitere)")
    merkmal_ids = models.JSONField(default=list, blank=True, help_text="Von WaWOK gesetzte Filtermerkmale (Eigenschafts-Optionen) im Shop")
    im_shop_aktiv = models.BooleanField(default=True)

    class Meta:
        verbose_name = "Shop-Artikel"
        verbose_name_plural = "Shop-Artikel"
        constraints = [models.UniqueConstraint(fields=["shop", "artikel"], name="shopartikel_eindeutig")]


class ShopVariante(models.Model):
    """Variante eines PC-Systems im Shop (wählbares Gehäuse, Version 0.62.23). schluessel „S“ = Standardgehäuse,
    sonst die ID des gewählten Gehäuseartikels. Über die Nummer findet der Bestellabruf System und Gehäuse wieder."""

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="varianten")
    artikel = models.ForeignKey(Artikel, on_delete=models.CASCADE, related_name="shop_varianten")
    schluessel = models.CharField(max_length=20)
    gehaeuse = models.ForeignKey(Artikel, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    nummer = models.CharField("Produktnummer im Shop", max_length=64)
    name = models.CharField("Name der Option", max_length=255, blank=True)
    produkt_id = models.CharField(max_length=64)
    stand = models.CharField(max_length=64, blank=True, help_text="Prüfsumme der zuletzt gesendeten Werte")
    bild_stand = models.CharField(max_length=300, blank=True, help_text="zuletzt gesendetes Bild (ID und Datei)")
    gesendet_am = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Shop-Variante"
        verbose_name_plural = "Shop-Varianten"
        constraints = [models.UniqueConstraint(fields=["shop", "artikel", "schluessel"], name="shopvariante_eindeutig"),
                       models.UniqueConstraint(fields=["shop", "nummer"], name="shopvariante_nummer_eindeutig")]

    def __str__(self):
        return self.nummer


class ShopKategorie(models.Model):
    """Zuordnung Kategorie ↔ Kategorie im Shop, sobald WaWOK sie per Namen eindeutig gefunden hat.
    Nur zugeordnete Shop-Kategorien schaltet WaWOK an oder aus; fremde bleiben unberührt."""

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="kategorien")
    kategorie = models.ForeignKey("stammdaten.Kategorie", on_delete=models.CASCADE, related_name="shop_zuordnungen")
    kategorie_id_extern = models.CharField(max_length=64)
    im_shop_aktiv = models.BooleanField(default=True)
    angelegt = models.BooleanField("von WaWOK angelegt", default=False,
                                   help_text="Nur von WaWOK angelegte Shop-Kategorien werden beim Umbenennen oder Verschieben in WaWOK nachgezogen")
    gesendete_texte = models.JSONField(default=dict, blank=True,
                                       help_text="Zuletzt gesendete Texte (Beschreibung, Metatitel, Keywords, Meta-Description); nur Änderungen gehen raus")

    class Meta:
        verbose_name = "Shop-Kategorie"
        verbose_name_plural = "Shop-Kategorien"
        constraints = [models.UniqueConstraint(fields=["shop", "kategorie"], name="shopkategorie_eindeutig")]


class SyncProtokoll(models.Model):
    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="protokolle")
    zeitpunkt = models.DateTimeField(default=timezone.now)
    art = models.CharField(max_length=20)  # bestellungen | abgleich
    erfolgreich = models.BooleanField(default=True)
    meldung = models.CharField(max_length=500)

    class Meta:
        verbose_name = "Shop-Protokoll"
        verbose_name_plural = "Shop-Protokoll"
        ordering = ["-zeitpunkt"]
        indexes = [models.Index(fields=["shop", "-zeitpunkt"], name="syncprotokoll_shop_zeit")]


def _zeilen(text: str) -> list:
    """Eintrag je Zeile (oder durch ; getrennt), ohne Leerzeichen am Rand und ohne leere."""
    return [t.strip() for t in re.split(r"[;\n]", text or "") if t.strip()]


class KatalogRegel(Zeitstempel):
    """Welche Preislistenartikel (Typ P) als Katalogartikel im Shop angeboten werden. Ein eigener Artikel entsteht erst,
    wenn die Ware eingeht (Fachregel Typ P); bis dahin steht im Shop nur das Angebot aus der Preisliste."""

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="katalogregeln")
    name = models.CharField("Name", max_length=100, help_text="z. B. „Peripherie Mäuse“")
    aktiv = models.BooleanField("aktiv", default=True)
    lieferant = models.ForeignKey("stammdaten.Lieferant", on_delete=models.PROTECT, related_name="katalogregeln")
    lieferanten_kategorien = models.TextField(
        "Kategorien des Lieferanten", blank=True,
        help_text="Eine je Zeile; trifft, wenn die Kategorie in der Preisliste den Text enthält (z. B. „Maus“). Leer = alle.")
    hersteller = models.TextField(
        "Hersteller", blank=True,
        help_text="Eine je Zeile; Groß-/Kleinschreibung, Punkte, Bindestriche und Leerzeichen zählen nicht, der Name in der Preisliste "
                  "darf mit dem Eintrag beginnen (z. B. „gskill“ trifft „G.Skill“, „Innovation“ trifft „Innovation IT“). Leer = alle.")
    einschluss = models.TextField(
        "Einschluss-Stichwörter", blank=True,
        help_text="Eine je Zeile; nur Artikel, deren Bezeichnung eine Zeile enthält (z. B. „Ryzen 5“). Mit „+“ müssen alle Teile "
                  "vorkommen, z. B. „DDR4 + 16GB“. Leer = alle.")
    ausschluss = models.TextField("Ausschluss-Stichwörter", blank=True,
                                  help_text="Eine je Zeile; Artikel, deren Bezeichnung das Wort enthält, kommen nicht in den Shop (z. B. „8GB“, „B-Ware“).")
    mindestbestand = models.PositiveIntegerField("Mindestbestand beim Lieferanten", default=5)
    ek_min = models.DecimalField("EK ab (netto)", max_digits=12, decimal_places=2, null=True, blank=True)
    ek_max = models.DecimalField("EK bis (netto)", max_digits=12, decimal_places=2, null=True, blank=True)
    aufschlag = models.DecimalField("Aufschlag %", max_digits=6, decimal_places=2, help_text="auf den EK aus der Preisliste")
    mindest_rohertrag = models.DecimalField(
        "Mindest-Rohertrag € (netto)", max_digits=8, decimal_places=2, null=True, blank=True,
        help_text="Leer = wie unter Globale Aufschläge. Die ,99-Rundung folgt ebenfalls den Globalen Aufschlägen.")
    kategorie = models.ForeignKey("stammdaten.Kategorie", on_delete=models.PROTECT, related_name="katalogregeln",
                                  verbose_name="Kategorie im Shop", help_text="Muss online sein.")
    lieferzeit_id = models.CharField("Lieferzeit-ID im Shop", max_length=64, blank=True,
                                     help_text="Shopware: Einstellungen → Lieferzeiten, ID aus der Adresse (z. B. für „2–4 Werktage“). Leer = Standard des Shops.")
    nur_mit_bild = models.BooleanField("nur mit Bild", default=True, help_text="Ohne Bild aus Icecat nicht in den Shop stellen.")

    class Meta:
        verbose_name = "Katalogregel"
        verbose_name_plural = "Katalogregeln"
        ordering = ["shop", "name"]

    def __str__(self):
        return self.name

    def clean(self):
        if self.ek_min is not None and self.ek_max is not None and self.ek_min > self.ek_max:
            raise ValidationError({"ek_max": "„EK bis“ muss mindestens „EK ab“ sein."})
        if self.aufschlag is not None and self.aufschlag < 0:
            raise ValidationError({"aufschlag": "Der Aufschlag darf nicht negativ sein."})

    @property
    def kategorien_liste(self) -> list:
        return _zeilen(self.lieferanten_kategorien)

    @property
    def hersteller_liste(self) -> list:
        return _zeilen(self.hersteller)

    @property
    def einschluss_liste(self) -> list:
        """Je Zeile die Teile, die alle in der Bezeichnung vorkommen müssen."""
        return [teile for teile in ([t.strip() for t in z.split("+") if t.strip()] for z in _zeilen(self.einschluss)) if teile]

    @property
    def ausschluss_liste(self) -> list:
        return _zeilen(self.ausschluss)


class KatalogArtikel(models.Model):
    """Ein Katalogartikel im Shop: Produktnummer = Herstellernummer, dahinter der Preislistenartikel mit dem günstigsten EK."""

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="katalogartikel")
    nummer = models.CharField("Produktnummer im Shop", max_length=100)
    preislistenartikel = models.ForeignKey("stammdaten.Preislistenartikel", on_delete=models.SET_NULL, null=True, blank=True,
                                           related_name="katalogartikel")
    regel = models.ForeignKey(KatalogRegel, on_delete=models.SET_NULL, null=True, blank=True, related_name="katalogartikel")
    produkt_id = models.CharField(max_length=64)
    gemeldeter_bestand = models.IntegerField(null=True, blank=True)
    gemeldeter_preis = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    im_shop_aktiv = models.BooleanField(default=True)
    angelegt_am = models.DateTimeField(default=timezone.now)
    merkmal_ids = models.JSONField(default=list, blank=True, help_text="Von WaWOK gesetzte Filtermerkmale (Eigenschafts-Optionen) im Shop")
    gesendet_am = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Katalogartikel"
        verbose_name_plural = "Katalogartikel"
        ordering = ["shop", "nummer"]
        constraints = [models.UniqueConstraint(fields=["shop", "nummer"], name="katalogartikel_eindeutig")]

    def __str__(self):
        return self.nummer


class KatalogSeo(models.Model):
    """SEO-Texte eines Katalogartikels je Shop und Produktnummer (Wunsch des Nutzers 19.12.2026). Getrennt vom Katalogartikel,
    damit die Texte bleiben, wenn der Artikel aus dem Shop fällt und später wiederkommt. Wird aus dem Katalogartikel nach dem
    Wareneingang ein eigener Artikel, übernimmt er leere SEO-Felder von hier."""

    shop = models.ForeignKey(Shop, on_delete=models.CASCADE, related_name="katalog_seo")
    nummer = models.CharField("Produktnummer im Shop", max_length=100)
    meta_titel = models.TextField("Metatitel", blank=True)
    meta_description = models.TextField("Meta-Description", blank=True)
    meta_keywords = models.TextField("Meta-Keywords", blank=True)
    keywords = models.TextField("Suchbegriffe", blank=True, help_text="Mit Komma getrennt.")
    kurzbeschreibung = models.TextField("Kurzbeschreibung", blank=True, help_text="Steht im Shop über der Beschreibung aus Icecat.")
    geaendert_am = models.DateTimeField(default=timezone.now)
    gesendet_am = models.DateTimeField(null=True, blank=True, help_text="Leer oder älter als „geändert“: geht beim nächsten Katalogabgleich hinaus.")

    class Meta:
        verbose_name = "SEO-Texte Katalogartikel"
        verbose_name_plural = "SEO-Texte Katalogartikel"
        ordering = ["shop", "nummer"]
        constraints = [models.UniqueConstraint(fields=["shop", "nummer"], name="katalogseo_eindeutig")]

    def __str__(self):
        return self.nummer

    @property
    def offen(self) -> bool:
        return self.gesendet_am is None or self.gesendet_am < self.geaendert_am


class Produktdaten(models.Model):
    """Bilder und Texte aus Icecat je Hersteller + Herstellernummer, damit nicht bei jedem Lauf neu gefragt wird."""

    schluessel = models.CharField(max_length=260, unique=True, help_text="hersteller|herstellernummer in Kleinbuchstaben")
    gefunden = models.BooleanField(default=False)
    titel = models.CharField(max_length=255, blank=True)
    beschreibung = models.TextField(blank=True, help_text="HTML, bereinigt")
    bilder = models.JSONField(default=list, blank=True, help_text="Bildadressen, das erste ist das Hauptbild")
    meldung = models.CharField(max_length=300, blank=True)
    abgerufen_am = models.DateTimeField(default=timezone.now)

    class Meta:
        verbose_name = "Produktdaten (Icecat)"
        verbose_name_plural = "Produktdaten (Icecat)"

    def __str__(self):
        return self.schluessel
