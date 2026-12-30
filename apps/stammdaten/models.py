"""
Stammdaten: Kunden, Lieferanten, Artikel – gemäß Pflichtenheft Abschnitt 9.

Gemeinsam für beide Mandanten: Kunden, Lieferanten, Artikel, Kategorien.
Pro Mandant getrennt: Kreditlimit, Kundennummer beim Lieferanten, Lieferanten-
Ansprechpartner, letzter EK.
"""
import hashlib
import logging
import os
import re
import uuid
from decimal import ROUND_HALF_UP, Decimal

from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone

from apps.kern.models import Mandant, Zeitstempel

GELD = {"max_digits": 12, "decimal_places": 2}
EK_GELD = {"max_digits": 12, "decimal_places": 4}


# ---------------------------------------------------------------------------
# Hilfstabellen
# ---------------------------------------------------------------------------

class Zahlungsbedingung(Zeitstempel):
    nummer = models.PositiveSmallIntegerField("Nummer", unique=True, null=True, blank=True)
    bezeichnung = models.CharField("Bezeichnung", max_length=100, unique=True)
    tage_netto = models.PositiveSmallIntegerField(
        "Rechnung fällig (Tage nach Belegdatum)", default=0,
        help_text="Belegdatum + diese Tage = Fälligkeitsdatum; ersetzt ff.ff.ffff im Belegtext.")
    tage_mahnung = models.PositiveSmallIntegerField(
        "Mahnung fällig (Tage nach Belegdatum)", default=0, help_text="Interne Frist für die Mahnung.")
    tage_lieferstop = models.PositiveSmallIntegerField(
        "Lieferstopp (Tage nach Belegdatum)", default=0, help_text="Interne Frist für den Lieferstopp.")
    skonto_tage = models.PositiveSmallIntegerField("Skontofrist (Tage)", default=0)
    skonto_prozent = models.DecimalField("Skonto %", max_digits=5, decimal_places=2, default=Decimal("0"))
    vorkasse = models.BooleanField("Vorkasse", default=False)
    lastschrift = models.BooleanField("SEPA-Lastschrift", default=False)
    druck_text = models.CharField("Text auf Beleg", max_length=255, blank=True)

    class Meta:
        verbose_name = "Zahlungsbedingung"
        verbose_name_plural = "Zahlungsbedingungen"
        ordering = ["nummer", "bezeichnung"]

    def __str__(self):
        return self.bezeichnung


class Anrede(Zeitstempel):
    """Stammtabelle Anrede für Kunden, Lieferanten und Ansprechpartner (1 Firma, 2 Herr, 3 Frau), in der Verwaltung erweiterbar.
    Für die Briefanrede („Sehr geehrter Herr …“) zählt die Bezeichnung „Herr“ bzw. „Frau“."""

    nummer = models.PositiveSmallIntegerField("Nummer", unique=True)
    bezeichnung = models.CharField("Bezeichnung", max_length=30, unique=True)

    class Meta:
        verbose_name = "Anrede"
        verbose_name_plural = "Anreden"
        ordering = ["nummer"]

    def __str__(self):
        return self.bezeichnung


def nummer_und_name(obj) -> str:
    """Anzeige in Auswahllisten der Masken: „8 – Vorkasse“."""
    nummer = getattr(obj, "nummer", None)
    return f"{nummer} – {obj}" if nummer is not None else str(obj)


class Steuersatz(Zeitstempel):
    nummer = models.PositiveSmallIntegerField("ID", unique=True, null=True, blank=True)
    gueltig_ab = models.DateField("gültig ab", null=True, blank=True)
    bezeichnung = models.CharField("Bezeichnung", max_length=50, unique=True)
    prozent = models.DecimalField("Prozent", max_digits=5, decimal_places=2)

    class Meta:
        verbose_name = "Steuersatz"
        verbose_name_plural = "Steuersätze"
        ordering = ["-prozent"]

    def __str__(self):
        return f"{self.bezeichnung} ({self.prozent} %)"

    @classmethod
    def standard(cls):
        """Standardsatz (Vorgabe des Nutzers 26.11.2026: ID 1 = Inland 19 %): ID 1, sonst Datensatz 1, sonst 19 %, sonst der höchste."""
        return (cls.objects.filter(nummer=1).first() or cls.objects.filter(nummer=None, pk=1).first()
                or cls.objects.filter(prozent=Decimal("19")).order_by("pk").first() or cls.objects.order_by("-prozent").first())

    @classmethod
    def finden(cls, wert, saetze=None):
        """Steuersatz über die ID (Mention-ID bzw. Datensatz: 1 = 19 %, 2 = 7 %) oder die Prozentzahl (19, 7 %); None = unbekannt."""
        saetze = list(cls.objects.all()) if saetze is None else saetze
        t = str(wert).strip().replace("%", "").replace(",", ".").strip()
        try:
            d = Decimal(t)
        except Exception:
            return None
        if not d.is_finite():
            return None
        if d == d.to_integral_value():
            treffer = next((s for s in saetze if s.nummer is not None and s.nummer == int(d)), None)
            treffer = treffer or next((s for s in saetze if s.nummer is None and s.pk == int(d)), None)
            if treffer:
                return treffer
        return next((s for s in saetze if s.prozent == d), None)


class Kategorie(Zeitstempel):
    nummer = models.CharField("Nummer", max_length=20, unique=True, null=True, blank=True)
    name = models.CharField("Name", max_length=150)
    eltern = models.ForeignKey("self", verbose_name="übergeordnet", on_delete=models.PROTECT,
                               null=True, blank=True, related_name="unterkategorien")
    aufschlag_vk1 = models.DecimalField("Aufschlag VK1 %", max_digits=6, decimal_places=2, null=True, blank=True)
    aufschlag_vk2 = models.DecimalField("Aufschlag VK2 %", max_digits=6, decimal_places=2, null=True, blank=True)
    aufschlag_vk3 = models.DecimalField("Aufschlag VK3 %", max_digits=6, decimal_places=2, null=True, blank=True)
    online = models.BooleanField("online", default=False,
                                 help_text="Nur Online-Kategorien (und deren Artikel) sind im Shop sichtbar. "
                                           "Unterkategorien sind nur online, wenn auch alle übergeordneten online sind.")
    # Texte für den Shop (Wunsch des Nutzers 18.12.2026): gehen beim Abgleich an die zugeordnete Shop-Kategorie; leer = im Shop unverändert
    kurzbeschreibung = models.TextField("Kurzbeschreibung", blank=True,
                                        help_text="Erscheint im Shop als Beschreibung über der Artikelliste der Kategorie.")
    meta_titel = models.TextField("Metatitel", blank=True, help_text="Titel für Suchmaschinen (höchstens 255 Zeichen werden gesendet).")
    keywords = models.TextField("Keywords", blank=True, help_text="Suchbegriffe, mit Komma getrennt.")
    meta_description = models.TextField("Meta-Description", blank=True,
                                        help_text="Beschreibung für Suchmaschinen (höchstens 255 Zeichen werden gesendet).")

    class Meta:
        verbose_name = "Kategorie"
        verbose_name_plural = "Kategorien"
        ordering = ["name"]

    def __str__(self):
        return f"{self.eltern} › {self.name}" if self.eltern_id else self.name

    def mit_nummer(self) -> str:
        """Pfad mit Nummer in Klammern, z. B. „PC-Systeme › Intel-PC (103102)“ – für alle Auswahllisten (Wunsch des Nutzers 07.12.2026)."""
        return f"{self} ({self.nummer})" if self.nummer else str(self)

    @staticmethod
    def nummer_vorschlaege() -> dict:
        """Nächste freie Nummer je Oberkategorie (Schlüssel: pk als Text, "" = oberste Ebene), nach dem Schema aus Mention:
        Nummer der Oberkategorie + fortlaufende Endung (103 → 103101, 103102 …; 103101 → 1031011 …). Die Länge der Endung
        richtet sich nach den vorhandenen Unterkategorien; ohne Unterkategorien: oberste Ebene und zweite Ebene dreistellig ab 101,
        darunter einstellig ab 1. Nur ein Vorschlag – die Nummer bleibt frei änderbar."""
        from collections import Counter, defaultdict
        alle = list(Kategorie.objects.values_list("pk", "nummer", "eltern_id"))
        nummer = {pk: (n or "").strip() for pk, n, _ in alle}
        eltern = {pk: e for pk, _, e in alle}
        vergeben = {n for n in nummer.values() if n}
        kinder = defaultdict(list)
        for pk, _, e in alle:
            kinder[e].append(pk)

        def tiefe(pk):
            t, gesehen = 0, set()
            while eltern.get(pk) is not None and pk not in gesehen:
                gesehen.add(pk)
                pk, t = eltern[pk], t + 1
            return t

        def vorschlag(eltern_pk):
            praefix = nummer.get(eltern_pk, "") if eltern_pk is not None else ""
            if eltern_pk is not None and not praefix.isdigit():
                return ""  # Oberkategorie ohne (numerische) Nummer: kein Schema ableitbar
            endungen = [nummer[k][len(praefix):] for k in kinder.get(eltern_pk, [])
                        if nummer[k].startswith(praefix) and len(nummer[k]) > len(praefix) and nummer[k][len(praefix):].isdigit()]
            if endungen:
                laenge = Counter(len(e) for e in endungen).most_common(1)[0][0]
                wert = max(int(e) for e in endungen if len(e) == laenge) + 1
            else:
                laenge = 3 if eltern_pk is None or tiefe(eltern_pk) == 0 else 1
                wert = 101 if laenge == 3 else 1
            while len(str(wert)) <= laenge:
                kandidat = praefix + str(wert).zfill(laenge)
                if kandidat not in vergeben:
                    return kandidat
                wert += 1
            return ""  # Endungen dieser Länge ausgeschöpft

        ergebnis = {"": vorschlag(None)}
        for pk, _, _ in alle:
            ergebnis[str(pk)] = vorschlag(pk)
        return ergebnis

    @staticmethod
    def offline_ids() -> set:
        """IDs aller Kategorien, die nicht wirksam online sind (selbst offline oder ein übergeordnetes offline)."""
        daten = {pk: (eltern, online) for pk, eltern, online in Kategorie.objects.values_list("pk", "eltern_id", "online")}
        ergebnis = set()
        for pk in daten:
            aktuell, gesehen = pk, set()
            while aktuell is not None and aktuell in daten and aktuell not in gesehen:
                gesehen.add(aktuell)
                if not daten[aktuell][1]:
                    ergebnis.add(pk)
                    break
                aktuell = daten[aktuell][0]
        return ergebnis

    def offline_grund(self):
        """None, wenn wirksam online; sonst die Kategorie, die sie offline hält (sie selbst oder ein Elternteil)."""
        aktuell, gesehen = self, set()
        while aktuell is not None and aktuell.pk not in gesehen:
            gesehen.add(aktuell.pk)
            if not aktuell.online:
                return aktuell
            aktuell = aktuell.eltern
        return None

    @property
    def wirksam_online(self) -> bool:
        return self.offline_grund() is None

    def mit_unterkategorien(self) -> set:
        ids, neu = {self.pk}, {self.pk}
        while neu:
            neu = set(Kategorie.objects.filter(eltern_id__in=neu).values_list("pk", flat=True)) - ids
            ids |= neu
        return ids


class Leistungskategorie(Zeitstempel):
    """Eigene Kategorien für Leistungsartikel (Typ L), getrennt von den Artikelkategorien."""

    nummer = models.CharField("Nummer", max_length=20, unique=True, null=True, blank=True)
    name = models.CharField("Name", max_length=150, unique=True)

    class Meta:
        verbose_name = "Leistungskategorie"
        verbose_name_plural = "Leistungskategorien"
        ordering = ["name"]

    def __str__(self):
        return self.name


class Hersteller(Zeitstempel):
    kennzeichen = models.CharField("ID / Kennzeichen", max_length=20, unique=True, null=True, blank=True)
    name = models.CharField("Name", max_length=150)
    online = models.BooleanField("Online", default=False)

    class Meta:
        verbose_name = "Hersteller"
        verbose_name_plural = "Hersteller"
        ordering = ["name"]

    def __str__(self):
        return self.name


# ---------------------------------------------------------------------------
# Gemeinsame Adress-/Firmenfelder für Kunde und Lieferant
# ---------------------------------------------------------------------------

class Gesellschaftsform(models.TextChoices):
    PRIVAT = "privat", "Privatperson"
    EINZEL = "einzel", "Einzelunternehmen"
    GBR = "gbr", "GbR"
    OHG = "ohg", "OHG"
    KG = "kg", "KG"
    GMBH = "gmbh", "GmbH"
    UG = "ug", "UG (haftungsbeschränkt)"
    GMBHCOKG = "gmbhcokg", "GmbH & Co. KG"
    AG = "ag", "AG"
    EV = "ev", "e. V."
    BEHOERDE = "behoerde", "Behörde / öffentlich"
    SONSTIGE = "sonstige", "Sonstige"


class Partner(Zeitstempel):
    """Abstrakte Basis: gemeinsame Felder von Kunde und Lieferant."""

    name1 = models.CharField("Name 1", max_length=150, db_index=True)
    name2 = models.CharField("Name 2", max_length=150, blank=True)
    name3 = models.CharField("Name 3", max_length=150, blank=True)
    strasse = models.CharField("Straße", max_length=200, blank=True)
    plz = models.CharField("PLZ", max_length=10, blank=True, db_index=True)
    ort = models.CharField("Ort", max_length=100, blank=True)
    land = models.CharField("Land (ISO)", max_length=2, default="DE")
    telefon = models.CharField("Telefon", max_length=50, blank=True)
    email = models.EmailField("E-Mail", blank=True)
    webseite = models.URLField("Webseite", blank=True)
    gesellschaftsform = models.CharField("Gesellschaftsform", max_length=20,
                                         choices=Gesellschaftsform.choices, blank=True)
    inhaber_gf = models.CharField("Inhaber / Geschäftsführer", max_length=200, blank=True)
    ust_id = models.CharField("USt-ID", max_length=20, blank=True)
    ust_id_geprueft_am = models.DateField("USt-ID geprüft am", null=True, blank=True)
    zahlungsbedingung = models.ForeignKey(Zahlungsbedingung, verbose_name="Zahlungsbedingung",
                                          on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    anrede = models.ForeignKey(Anrede, verbose_name="Anrede", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    standard_versandart = models.ForeignKey(
        "verkauf.Versandart", verbose_name="Standard-Versandart", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        help_text="Wird in neue Belege bzw. Bestellungen übernommen (samt Kosten), dort änderbar.")
    email_weitere = models.TextField(
        "weitere E-Mail-Adressen", blank=True,
        help_text="Komma oder Zeilenumbruch; werden bei Rechnungen, Gutschriften und Mahnungen mit angeschrieben.")
    hinweis = models.TextField("Hinweis (wird beim Öffnen angezeigt)", blank=True)
    # Bankverbindung
    kontoinhaber = models.CharField("Kontoinhaber", max_length=150, blank=True)
    iban = models.CharField("IBAN", max_length=34, blank=True)
    bic = models.CharField("BIC", max_length=11, blank=True)
    bank = models.CharField("Bank", max_length=100, blank=True)
    gesperrt = models.BooleanField("gesperrt", default=False)
    anonymisiert = models.BooleanField("anonymisiert (DSGVO)", default=False, editable=False)

    class Meta:
        abstract = True

    def __str__(self):
        return f"{self.nummer} – {self.name1}"


# ---------------------------------------------------------------------------
# Kunden
# ---------------------------------------------------------------------------

class Kundenart(models.TextChoices):
    ENDKUNDE = "endkunde", "Endkunde"
    GEWERBLICH = "gewerblich", "gewerblicher Endkunde"
    WIEDERVERKAEUFER = "wiederverkaeufer", "Wiederverkäufer"


class Steuerart(models.IntegerChoices):
    """Vorgabe des Nutzers 26.11.2026 (IDs wie in Mention): bei EG-Ausland und Drittland werden alle Preise ohne MwSt berechnet."""
    INLAND = 1, "1 – mit MwSt (Inland)"
    EG = 2, "2 – EG-Ausland (ohne MwSt)"
    DRITTLAND = 3, "3 – Drittland (ohne MwSt)"


class Preisstufe(models.IntegerChoices):
    VK1 = 1, "VK1 – Endkunden"
    VK2 = 2, "VK2 – gewerbliche Endkunden"
    VK3 = 3, "VK3 – Händler"


class Kunde(Partner):
    nummer = models.CharField("Kundennummer", max_length=20, unique=True)
    kundenart = models.CharField("Kundenart", max_length=20, choices=Kundenart.choices,
                                 default=Kundenart.ENDKUNDE)
    preisstufe = models.PositiveSmallIntegerField("Preisstufe", choices=Preisstufe.choices,
                                                  default=Preisstufe.VK1)
    steuerart = models.PositiveSmallIntegerField(
        "Steuerart", choices=Steuerart.choices, default=Steuerart.INLAND,
        help_text="EG-Ausland und Drittland: alle Preise ohne MwSt. EG-Ausland nur mit USt-ID – ohne sie lässt sich die Rechnung "
                  "nicht abschließen. Offene Belege des Kunden werden beim Speichern neu gerechnet.")
    erstkontakt = models.DateField("Erstkontakt", auto_now_add=True)
    leitweg_id = models.CharField("Leitweg-ID (XRechnung)", max_length=46, blank=True,
                                  help_text="Nur für Behörden/öffentliche Auftraggeber: Pflichtangabe der XRechnung.")
    # SEPA-Lastschriftmandat
    lastschrift = models.BooleanField(
        "Lastschrift", default=False,
        help_text="Nur mit Haken erscheinen Rechnungen des Kunden im Lastschrift-Einzug (Finanzen → Zahlungen Kunden).")
    sepa_mandatsreferenz = models.CharField("SEPA-Mandatsreferenz", max_length=35, blank=True)
    sepa_mandat_datum = models.DateField("SEPA-Mandat Datum", null=True, blank=True)

    class Meta:
        verbose_name = "Kunde"
        verbose_name_plural = "Kunden"
        ordering = ["nummer"]

    def save(self, *args, **kwargs):
        vorher = Kunde.objects.filter(pk=self.pk).values_list("steuerart", "ust_id").first() if self.pk else None
        super().save(*args, **kwargs)
        if vorher and vorher[0] != self.steuerart:
            self.offene_belege_neu_rechnen()

    def offene_belege_neu_rechnen(self):
        """Entscheidung des Nutzers 26.11.2026: ändert sich die Steuerart, bekommen offene Belege (Angebot, Bestellung, nicht
        abgeschlossene Rechnung …) die neue Steuer; abgeschlossene bleiben unverändert (GoBD)."""
        for beleg in self.belege.filter(abgeschlossen=False):
            if beleg.steuerart_uebernehmen():
                beleg.berechne()


class KundeMandant(Zeitstempel):
    """Mandantenbezogene Kundendaten (Kreditlimit, Newsletter-Einwilligung)."""

    kunde = models.ForeignKey(Kunde, on_delete=models.CASCADE, related_name="mandantendaten")
    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT)
    kreditlimit = models.DecimalField("Kreditlimit", null=True, blank=True, **GELD)
    newsletter = models.BooleanField("Newsletter-Einwilligung", default=False)
    newsletter_bestaetigt_am = models.DateTimeField("Double-Opt-in bestätigt am", null=True, blank=True)

    class Meta:
        verbose_name = "Kundendaten pro Mandant"
        verbose_name_plural = "Kundendaten pro Mandant"
        constraints = [models.UniqueConstraint(fields=["kunde", "mandant"], name="kunde_mandant_eindeutig")]

    def __str__(self):
        return f"{self.kunde.nummer} @ {self.mandant}"


class Anschriftart(models.TextChoices):
    RECHNUNG = "rechnung", "Rechnungsanschrift"
    VERSAND = "versand", "Versandanschrift"


class Kundenanschrift(Zeitstempel):
    kunde = models.ForeignKey(Kunde, on_delete=models.CASCADE, related_name="anschriften")
    art = models.CharField("Art", max_length=10, choices=Anschriftart.choices)
    standard = models.BooleanField("Standard", default=False)
    name1 = models.CharField("Name 1", max_length=150)
    name2 = models.CharField("Name 2", max_length=150, blank=True)
    name3 = models.CharField("Name 3", max_length=150, blank=True)
    strasse = models.CharField("Straße", max_length=200)
    plz = models.CharField("PLZ", max_length=10)
    ort = models.CharField("Ort", max_length=100)
    land = models.CharField("Land (ISO)", max_length=2, default="DE")

    class Meta:
        verbose_name = "Anschrift"
        verbose_name_plural = "Anschriften"
        ordering = ["art", "-standard", "name1"]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        if self.standard:  # nur eine Standardanschrift je Art
            Kundenanschrift.objects.filter(kunde=self.kunde, art=self.art, standard=True) \
                .exclude(pk=self.pk).update(standard=False)

    def __str__(self):
        return f"{self.get_art_display()}: {self.name1}, {self.plz} {self.ort}"


class Ansprechpartner(Zeitstempel):
    """Ansprechpartner eines Kunden (gemeinsam) oder eines Lieferanten (pro Mandant)."""

    kunde = models.ForeignKey(Kunde, on_delete=models.CASCADE, null=True, blank=True,
                              related_name="ansprechpartner")
    lieferant = models.ForeignKey("Lieferant", on_delete=models.CASCADE, null=True, blank=True,
                                  related_name="ansprechpartner")
    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT, null=True, blank=True,
                                help_text="Nur bei Lieferanten: für welchen Mandanten.")
    anrede = models.ForeignKey("Anrede", verbose_name="Anrede", on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    vorname = models.CharField("Vorname", max_length=100, blank=True)
    nachname = models.CharField("Nachname", max_length=100)
    abteilung = models.CharField("Abteilung / Position", max_length=100, blank=True)
    email = models.EmailField("E-Mail", blank=True)
    telefon = models.CharField("Telefon", max_length=50, blank=True)
    durchwahl = models.CharField("Durchwahl", max_length=20, blank=True)
    mobil = models.CharField("Mobil", max_length=50, blank=True)
    hauptkontakt = models.BooleanField("Hauptkontakt", default=False)
    # Onlineshop-Zugang: Konto wird in Shopware angelegt, Passwort setzt der Kunde per Link.
    shop_zugang = models.BooleanField("Onlineshop-Zugang", default=False)
    shopware_kunden_id = models.CharField("Shopware-Kunden-ID", max_length=64, blank=True, editable=False)

    class Meta:
        verbose_name = "Ansprechpartner"
        verbose_name_plural = "Ansprechpartner"
        ordering = ["-hauptkontakt", "nachname"]
        constraints = [
            models.CheckConstraint(
                condition=(models.Q(kunde__isnull=False, lieferant__isnull=True)
                           | models.Q(kunde__isnull=True, lieferant__isnull=False)),
                name="ansprechpartner_genau_ein_partner",
            )
        ]

    def __str__(self):
        return f"{self.vorname} {self.nachname}".strip()


# ---------------------------------------------------------------------------
# Lieferanten
# ---------------------------------------------------------------------------

class Waehrung(models.TextChoices):
    """Währung einer Lieferantenrechnung (Wunsch des Nutzers 08.12.2026). Gebucht wird immer in Euro, der Betrag in der
    Fremdwährung steht zur Info daneben; der Kurs ergibt sich aus beiden Beträgen."""
    EUR = "EUR", "EUR – Euro"
    USD = "USD", "USD – US-Dollar"
    GBP = "GBP", "GBP – Pfund"
    CHF = "CHF", "CHF – Franken"
    CNY = "CNY", "CNY – Yuan"


class Lieferant(Partner):
    nummer = models.CharField("Lieferantennummer", max_length=20, unique=True)
    steuerart = models.PositiveSmallIntegerField(
        "Steuerart", choices=Steuerart.choices, default=Steuerart.INLAND,
        help_text="EG-Ausland und Drittland: Rechnungen und Gutschriften ohne USt (Netto = Brutto).")
    waehrung = models.CharField(
        "Währung", max_length=3, choices=Waehrung.choices, default=Waehrung.EUR,
        help_text="Vorgabe beim Erfassen von Rechnungen. Bei Fremdwährung den Betrag der Rechnung und den gezahlten Euro-Betrag eingeben, "
                  "der Kurs wird daraus berechnet.")
    kurzname = models.CharField("Kurzname", max_length=30, blank=True,
                                help_text="Steht in Suchlisten neben den Preislistenartikeln, z. B. API, Kosatec, Ingram.")
    mindestbestellwert = models.DecimalField("Mindestbestellwert netto", null=True, blank=True, **GELD)
    versandkosten = models.DecimalField("Versandkosten netto je Bestellung", null=True, blank=True, **GELD)
    versandkostenfrei_ab = models.DecimalField("versandkostenfrei ab netto", null=True, blank=True, **GELD)
    lieferzeit_tage = models.PositiveSmallIntegerField("Lieferzeit (Tage)", null=True, blank=True)

    class Meta:
        verbose_name = "Lieferant"
        verbose_name_plural = "Lieferanten"
        ordering = ["nummer"]

    @property
    def ust_satz(self) -> Decimal:
        """Steuersatz für Rechnungen und Gutschriften des Lieferanten: 19 % im Inland, sonst 0 %."""
        return Decimal("19") if self.steuerart == Steuerart.INLAND else Decimal("0")

    @property
    def kurz(self) -> str:
        """Kurzname für Listen; ohne Eintrag das erste Wort des Namens."""
        return self.kurzname or (self.name1.split() or [self.nummer])[0]


def lieferanten_auswahl(gesperrte: bool = False):
    """Lieferanten für Auswahlfelder, alphabetisch nach Kurzname (ohne Eintrag nach Name 1); Standard ohne gesperrte."""
    from django.db.models.functions import Coalesce, Lower, NullIf
    liste = Lieferant.objects.all() if gesperrte else Lieferant.objects.filter(gesperrt=False)
    return liste.order_by(Lower(Coalesce(NullIf("kurzname", models.Value("")), "name1")), Lower("name1"), "nummer")


class LieferantMandant(Zeitstempel):
    """Pro Mandant: eigene Kundennummer beim Lieferanten."""

    lieferant = models.ForeignKey(Lieferant, on_delete=models.CASCADE, related_name="mandantendaten")
    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT)
    unsere_kundennummer = models.CharField("unsere Kundennummer", max_length=50, blank=True)

    class Meta:
        verbose_name = "Lieferantendaten pro Mandant"
        verbose_name_plural = "Lieferantendaten pro Mandant"
        constraints = [models.UniqueConstraint(fields=["lieferant", "mandant"], name="lieferant_mandant_eindeutig")]

    def __str__(self):
        return f"{self.lieferant.nummer} @ {self.mandant}"


# ---------------------------------------------------------------------------
# Artikel
# ---------------------------------------------------------------------------

class Artikeltyp(models.TextChoices):
    A = "A", "A – Lagerartikel"
    P = "P", "P – Lieferantenprodukt"
    L = "L", "L – Leistung"
    G = "G", "G – Gruppe"


class EkHerkunft(models.TextChoices):
    MANUELL = "manuell", "manuell"
    IMPORT = "import", "Import"
    WARENEINGANG = "wareneingang", "Wareneingang"


KENNUNGEN = ("ean", "amazon_asin", "amazon_sku", "amazon_fnsku", "isbn", "upc", "ebay_id")  # werden in jeder Artikelsuche durchsucht


def isbn_normalisieren(text):
    """ISBN ohne Bindestriche und Leerzeichen, X in Großbuchstaben."""
    return (text or "").replace("-", "").replace(" ", "").upper()


def isbn_gueltig(isbn):
    """Prüfziffer von ISBN-10 (Summe gewichtet mod 11) bzw. ISBN-13 (Gewichte 1/3 mod 10); erwartet normalisierten Text."""
    if len(isbn) == 10 and isbn[:9].isdigit() and (isbn[9].isdigit() or isbn[9] == "X"):
        summe = sum((10 - i) * int(z) for i, z in enumerate(isbn[:9])) + (10 if isbn[9] == "X" else int(isbn[9]))
        return summe % 11 == 0
    if len(isbn) == 13 and isbn.isascii() and isbn.isdigit():
        return sum(int(z) * (1 if i % 2 == 0 else 3) for i, z in enumerate(isbn)) % 10 == 0
    return False


def kennungen_filter(wort):
    """Q-Objekt: Wort steht in einer der Kennungen (EAN, ASIN, SKU, FNSKU, ISBN, UPC, eBay-ID); ISBN auch ohne Bindestriche."""
    bedingung = models.Q()
    for feld in KENNUNGEN:
        bedingung |= models.Q(**{f"{feld}__icontains": wort})
    sauber = isbn_normalisieren(wort)
    if sauber and sauber != wort:
        bedingung |= models.Q(isbn__icontains=sauber)
    return bedingung


class ArtikelQuerySet(models.QuerySet):
    @staticmethod
    def _alle_kategorien_offline():
        """Q: Artikel mit mindestens einer Kategorie (Haupt- oder weitere), von denen keine wirksam online ist.
        Artikel ganz ohne Kategorie gehören nicht dazu."""
        offline = Kategorie.offline_ids()
        durchgang = Artikel.weitere_kategorien.through.objects
        weitere_online = durchgang.exclude(kategorie_id__in=offline).values("artikel_id")
        weitere_alle = durchgang.values("artikel_id")
        return (models.Q(kategorie_id__in=offline) | models.Q(kategorie__isnull=True, pk__in=weitere_alle)) & ~models.Q(pk__in=weitere_online)

    def shop_sichtbar(self):
        """Die eine Regel für „im Shop sichtbar“: online, aktiv und keine Kategorie oder mindestens eine
        Kategorie (Haupt- oder weitere) wirksam online."""
        return self.filter(online=True, nicht_aktiv=False).exclude(self._alle_kategorien_offline())

    def wegen_kategorie_offline(self):
        """Artikel mit gesetztem Online-Häkchen, die nur wegen ihrer Kategorien nicht im Shop stehen (alle offline)."""
        return self.filter(online=True, nicht_aktiv=False).filter(self._alle_kategorien_offline())


class ArtikelnummerVergeben(ValueError):
    """Die Artikelnummer gehört schon einem anderen Artikel (gleich welcher Typ, Groß-/Kleinschreibung egal)."""


class Artikel(Zeitstempel):
    nummer = models.CharField("Artikelnummer", max_length=40, unique=True)
    typ = models.CharField("Typ", max_length=1, choices=Artikeltyp.choices, default=Artikeltyp.A)
    bezeichnung = models.CharField("Bezeichnung", max_length=255, db_index=True)
    bezeichnung_erweitert = models.TextField(
        "erweiterte Bezeichnung", blank=True,
        help_text="Wird zugleich als Langbeschreibung im Shop verwendet.")
    kategorie = models.ForeignKey(Kategorie, on_delete=models.PROTECT, null=True, blank=True)
    leistungskategorie = models.ForeignKey(Leistungskategorie, on_delete=models.PROTECT, null=True, blank=True, related_name="artikel",
                                           verbose_name="Leistungskategorie")
    kosten = models.DecimalField("Kosten (EK) netto", null=True, blank=True, validators=[MinValueValidator(0)],
                                 help_text="Eigener Aufwand je Einheit; zählt als EK für die Marge, steht nie auf dem Beleg.", **GELD)
    hersteller = models.ForeignKey(Hersteller, on_delete=models.PROTECT, null=True, blank=True)
    herstellernummer = models.CharField("Herstellernummer", max_length=100, blank=True, db_index=True)
    ean = models.CharField("EAN", max_length=14, blank=True, db_index=True)
    # Kennungen für Marktplätze und Bücher (Entscheidung 19.11.2026); alle werden in jeder Artikelsuche wie die EAN gefunden
    amazon_asin = models.CharField("Amazon ASIN", max_length=10, blank=True, db_index=True)
    amazon_sku = models.CharField("Amazon SKU", max_length=60, blank=True, db_index=True)
    amazon_fnsku = models.CharField("Amazon FNSKU", max_length=10, blank=True, db_index=True)
    isbn = models.CharField("ISBN", max_length=17, blank=True, db_index=True, help_text="ISBN-10 oder ISBN-13, Bindestriche erlaubt.")
    upc = models.CharField("UPC", max_length=12, blank=True, db_index=True, help_text="12 Ziffern.")
    ebay_id = models.CharField("eBay-ID", max_length=40, blank=True, db_index=True)
    weitere_kategorien = models.ManyToManyField(Kategorie, blank=True, related_name="artikel_weitere", verbose_name="weitere Kategorien",
                                                help_text="Zusätzlich zur Hauptkategorie; gilt auch im Shop.")
    laenge_cm = models.DecimalField("Länge (cm)", max_digits=8, decimal_places=2, null=True, blank=True)
    breite_cm = models.DecimalField("Breite (cm)", max_digits=8, decimal_places=2, null=True, blank=True)
    hoehe_cm = models.DecimalField("Höhe (cm)", max_digits=8, decimal_places=2, null=True, blank=True)
    gewicht_kg = models.DecimalField("Gewicht (kg)", max_digits=9, decimal_places=3, null=True, blank=True)
    garantie_monate = models.PositiveSmallIntegerField("Garantie (Monate)", null=True, blank=True)
    nicht_aktiv = models.BooleanField("nicht aktiv", default=False)
    ohne_lieferantenupdate = models.BooleanField(
        "ohne Lieferantenupdate", default=False,
        help_text="Unabhängig von den Lieferanten: WaWOK nimmt den Artikel nie automatisch offline; online und offline nur von Hand (z. B. Windows, Office, Server-Lizenzen).")
    mengeneinheit = models.CharField("Mengeneinheit", max_length=20, default="Stück")
    eol_datum = models.DateField("EOL-Datum (Auslauf)", null=True, blank=True)
    nachfolger = models.ForeignKey("self", on_delete=models.SET_NULL, null=True, blank=True, related_name="vorgaenger",
                                   verbose_name="Nachfolger (ersetzen durch)")
    sperrgut = models.BooleanField("Sperrgut", default=False)
    zolltarifnummer = models.CharField("Zolltarifnummer", max_length=20, blank=True)
    esd_key = models.BooleanField("ESD-Key-Artikel (Lizenzschlüssel)", default=False,
                                  help_text="Beim Verkauf wird automatisch ein Key aus dem Key-Bestand zugeordnet.")
    download_link = models.URLField(
        "Download-Link", max_length=500, blank=True,
        help_text="Steht auf Bestellbestätigung, Lieferschein und Rechnung sowie in der Mail dazu (gleich für alle Kunden).")
    anleitung_link = models.URLField(
        "Link Installationsanleitung", max_length=500, blank=True,
        help_text="Adresse der Installationsanleitung auf der Webseite; wird wie der Download-Link mitgeschickt.")
    bild_mitsenden = models.BooleanField(
        "Bild beim Angebot mitsenden", default=False,
        help_text="Das Hauptbild (Position 1) geht als Anhang mit, sobald der Artikel in einem Angebot steht und es per E-Mail gesendet wird.")
    steuersatz = models.ForeignKey(Steuersatz, on_delete=models.PROTECT)
    kostenstelle = models.CharField("Kostenstelle", max_length=20, blank=True,
                                    help_text="Für die Buchhaltung (DATEV: KOST1), z. B. 100 Hardware, 200 Werkstatt.")
    # Preise (netto). Leer = aus Aufschlag berechnet.
    # übernommener EK: Preisimport (Zeitplan „Günstigster EK“, Preis-Assistent) bzw. Altbestand aus Mention; der Wareneingang ändert ihn nicht
    durchschnitts_ek = models.DecimalField("EK netto (Import)", null=True, blank=True, editable=False, **EK_GELD)
    ek_manuell = models.DecimalField("EK-Preis netto", null=True, blank=True, validators=[MinValueValidator(0)],
                                     help_text="Basis, solange es keinen Import-EK aus einer Preisliste gibt.", **GELD)
    ek_herkunft = models.CharField("EK-Herkunft", max_length=12, choices=EkHerkunft.choices, blank=True, editable=False)
    ek_geaendert_am = models.DateTimeField("EK geändert am", null=True, blank=True, editable=False)
    ohne_lieferant_offline_am = models.DateTimeField(
        "wegen „kein Lieferant“ offline seit", null=True, blank=True, editable=False,
        help_text="Von WaWOK gesetzt (apps/einkauf/ohne_quelle.py); der Shopabgleich deaktiviert solche Artikel ohne die 50er-Grenze. "
                  "Wird der Artikel wieder online und aktiv, entfällt der Merker.")
    ohne_lieferant_grund = models.CharField("Grund für „offline“", max_length=200, blank=True, editable=False)

    def nummer_vergeben(self):
        """Artikel mit derselben Nummer – über alle Typen (A, G, L), ohne Unterschied von Groß- und Kleinschreibung und ohne
        Leerzeichen am Rand (Regel des Nutzers 02.12.2026: Artikelnummern sind auch typübergreifend nie doppelt). None = frei."""
        nummer = (self.nummer or "").strip()
        if not nummer:
            return None
        return Artikel.objects.filter(nummer__iexact=nummer).exclude(pk=self.pk).only("nummer", "typ").first()

    def nummer_doppelt_text(self, vorhanden) -> str:
        return (f"Die Artikelnummer {self.nummer.strip()} ist schon vergeben: {vorhanden.nummer} ist ein "
                f"{vorhanden.get_typ_display()}-Artikel. Artikelnummern dürfen auch zwischen A, G und L nie doppelt sein.")

    def save(self, *args, **kwargs):
        self.nummer = (self.nummer or "").strip()
        if not self.nummer:
            raise ValueError("Die Artikelnummer fehlt.")
        vorhanden = self.nummer_vergeben()
        if vorhanden is not None:  # letzte Sperre für jeden Weg (Maske, Kopie, Importe, Wareneingang): nie still doppelt
            raise ArtikelnummerVergeben(self.nummer_doppelt_text(vorhanden))
        if self.typ == Artikeltyp.L:  # Leistung: keine Maße, kein Gewicht, kein Versand, nicht im Shop
            self.laenge_cm = self.breite_cm = self.hoehe_cm = self.gewicht_kg = None
            self.sperrgut, self.esd_key, self.online = False, False, False
            self.zolltarifnummer = ""
            self.kategorie = None  # Leistungen haben eigene Kategorien
        else:
            self.leistungskategorie, self.kosten = None, None
        if self.typ != Artikeltyp.A:  # Gruppen rechnen aus den Komponenten, Leistungen haben Kosten
            self.ek_manuell = None
        if self.ohne_lieferant_offline_am and self.online and not self.nicht_aktiv:  # wieder online: Merker „kein Lieferant“ entfällt
            self.ohne_lieferant_offline_am, self.ohne_lieferant_grund = None, ""
            if kwargs.get("update_fields") is not None:
                kwargs["update_fields"] = set(kwargs["update_fields"]) | {"ohne_lieferant_offline_am", "ohne_lieferant_grund"}
        super().save(*args, **kwargs)
        from django.core.cache import cache
        cache.delete("wwok_vk_unter_ek")  # Glocke „VK unter EK“ nach einer Änderung sofort neu rechnen (apps/kern/kontext.py)

    def ek_datum(self, quelle):
        """Datum der letzten EK-Änderung, nur wenn es zur angezeigten Quelle passt (sonst stünde ein fremdes Datum daneben)."""
        passend = {"manuell": EkHerkunft.MANUELL, "Wareneingang": EkHerkunft.WARENEINGANG, "Preisimport": EkHerkunft.IMPORT}
        return self.ek_geaendert_am if passend.get(quelle) == self.ek_herkunft else None

    def ek_herkunft_setzen(self, herkunft):
        """Merkt, wer den EK zuletzt gesetzt hat (manuell, Import; „Wareneingang“ nur noch bei Altdaten), mit Zeitpunkt."""
        from django.utils import timezone
        self.ek_herkunft, self.ek_geaendert_am = herkunft, timezone.now()

    @property
    def ek_errechnet(self):
        return _ek_quelle(self)[0]

    vk1 = models.DecimalField("VK1 netto", null=True, blank=True, **GELD)
    vk2 = models.DecimalField("VK2 netto", null=True, blank=True, **GELD)
    vk3 = models.DecimalField("VK3 netto", null=True, blank=True, **GELD)
    aufschlag_vk1 = models.DecimalField("Aufschlag VK1 %", max_digits=6, decimal_places=2, null=True, blank=True)
    aufschlag_vk2 = models.DecimalField("Aufschlag VK2 %", max_digits=6, decimal_places=2, null=True, blank=True)
    aufschlag_vk3 = models.DecimalField("Aufschlag VK3 %", max_digits=6, decimal_places=2, null=True, blank=True)
    uvp = models.DecimalField("UVP netto (empfohlener VK)", null=True, blank=True, validators=[MinValueValidator(0)], **GELD)
    ek3 = models.DecimalField("EK-Preis 3 netto", null=True, blank=True, validators=[MinValueValidator(0)], **EK_GELD)
    sonder_ek = models.DecimalField("Sonder-EK netto", null=True, blank=True, validators=[MinValueValidator(0)], **EK_GELD)
    sonder_ek_von = models.DateField("Sonder-EK gültig von", null=True, blank=True)
    sonder_ek_bis = models.DateField("Sonder-EK gültig bis", null=True, blank=True)
    vk_min = models.DecimalField("VK-Untergrenze netto", null=True, blank=True, validators=[MinValueValidator(0)], **GELD,
                                 help_text="Darunter warnt der Beleg.")
    vk_max = models.DecimalField("VK-Obergrenze netto", null=True, blank=True, validators=[MinValueValidator(0)], **GELD,
                                 help_text="Darüber warnt der Beleg.")
    preiseinheit = models.PositiveIntegerField("Preiseinheit (VK gilt je n Stück)", default=1, validators=[MinValueValidator(1)])
    # Grundpreis nach Preisangabenverordnung: Preis × Faktor = Preis je Bezugsgröße (z. B. Faktor 10 bei 100 g → Preis je kg)
    grundpreis_faktor = models.DecimalField("Grundpreis-Faktor", max_digits=12, decimal_places=6, null=True, blank=True,
                                            validators=[MinValueValidator(0)], help_text="Preis × Faktor = Grundpreis, z. B. 10 bei 100 g je kg.")
    grundpreis_einheit = models.CharField("Grundpreis-Einheit", max_length=10, blank=True, help_text="z. B. kg, l, m, 100 g")
    # Online (eine Checkbox für Shop, eBay, Kaufland)
    online = models.BooleanField("online", default=False)
    kurzbeschreibung = models.TextField("Kurzbeschreibung", blank=True)
    keywords = models.TextField("Keywords", blank=True)
    meta_titel = models.TextField("Metatitel", blank=True)
    meta_description = models.TextField("Meta-Description", blank=True)
    meta_keywords = models.TextField("Meta-Keywords", blank=True)

    objects = ArtikelQuerySet.as_manager()

    class Meta:
        verbose_name = "Artikel"
        verbose_name_plural = "Artikel"
        ordering = ["nummer"]

    def __str__(self):
        return f"{self.nummer} – {self.bezeichnung}"

    def clean(self):
        super().clean()
        fehler = {}
        if self.nummer:
            self.nummer = self.nummer.strip()
            vorhanden = self.nummer_vergeben()
            if vorhanden is not None:
                fehler["nummer"] = self.nummer_doppelt_text(vorhanden)
        if self.isbn:
            sauber = isbn_normalisieren(self.isbn)
            if isbn_gueltig(sauber):
                self.isbn = sauber  # ohne Bindestriche gespeichert, damit die Suche sie findet
            else:
                fehler["isbn"] = "Keine gültige ISBN-10 oder ISBN-13 (Prüfziffer stimmt nicht)."
        if self.upc and not (self.upc.isascii() and self.upc.isdigit()):
            fehler["upc"] = "Der UPC besteht nur aus Ziffern."
        if self.vk_min is not None and self.vk_max is not None and self.vk_min > self.vk_max:
            fehler["vk_max"] = "Die Obergrenze darf nicht unter der Untergrenze liegen."
        if self.sonder_ek_von and self.sonder_ek_bis and self.sonder_ek_bis < self.sonder_ek_von:
            fehler["sonder_ek_bis"] = "Der Sonder-EK darf nicht vor seinem Beginn enden."
        if fehler:
            raise ValidationError(fehler)

    def grundpreis(self, preis):
        """Grundpreis nach Preisangabenverordnung: Preis × Faktor, auf 2 Stellen kaufmännisch gerundet; None ohne Preis oder Faktor.
        Die Preiseinheit (VK gilt je n Stück) wird hier nicht eingerechnet: der Faktor bezieht sich auf den übergebenen Preis."""
        if preis is None or not self.grundpreis_faktor:
            return None
        return (Decimal(preis) * self.grundpreis_faktor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def grundpreis_text(self, preis):
        """z. B. „12,50 € / kg“; leer, wenn kein Grundpreis berechenbar ist."""
        wert = self.grundpreis(preis)
        if wert is None or not self.grundpreis_einheit:
            return ""
        return f"{wert:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".") + f" € / {self.grundpreis_einheit}"


class Leistungsartikel(Artikel):
    """Sicht auf die Artikel vom Typ L für die Verwaltung."""

    class Meta:
        proxy = True
        verbose_name = "Leistungsartikel"
        verbose_name_plural = "Leistungsartikel"


class ArtikelMandant(Zeitstempel):
    """Pro Mandant: letzter EK (Bestände folgen im Lagermodul)."""

    artikel = models.ForeignKey(Artikel, on_delete=models.CASCADE, related_name="mandantendaten")
    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT)
    letzter_ek = models.DecimalField("letzter EK", null=True, blank=True, **EK_GELD)
    letzter_ek_datum = models.DateField("letzter EK am", null=True, blank=True)
    lagerplatz = models.CharField("Lagerplatz (Regal/Fach)", max_length=40, blank=True)
    mindestbestand = models.PositiveIntegerField("Mindestbestand", null=True, blank=True)
    maximalbestand = models.PositiveIntegerField("Maximalbestand", null=True, blank=True)
    # VK-Kalkulation (Issue 12, Schritt 1): EK-Quellen pro Mandant. ek_import (Preislisten) ist mandantenübergreifend und liegt am Artikel.
    ek_we = models.DecimalField("EK letzter Wareneingang", null=True, blank=True, editable=False, **EK_GELD)
    ek_avg = models.DecimalField("Ø-EK (gleitend)", null=True, blank=True, editable=False, **EK_GELD)
    ek2 = models.DecimalField("EK2 (manuell)", null=True, blank=True, validators=[MinValueValidator(0)], **EK_GELD)
    ek2_datum = models.DateTimeField("EK2 geändert am", null=True, blank=True, editable=False)
    ek2_fix = models.BooleanField("EK2 gilt immer als Kalkulationsbasis", default=False)
    vk_fix1 = models.BooleanField("VK1 fest", default=False)
    vk_fix2 = models.BooleanField("VK2 fest", default=False)
    vk_fix3 = models.BooleanField("VK3 fest", default=False)
    warnungen_aus = models.BooleanField("keine Warnungen im Preis-Radar", default=False)

    def save(self, *args, **kwargs):
        felder = kwargs.get("update_fields")
        if felder is None or "ek2" in felder:  # ek2_datum wird bei jeder Änderung von ek2 gesetzt
            alt = type(self).objects.filter(pk=self.pk).values_list("ek2", flat=True).first() if self.pk else None
            if alt != self.ek2:
                self.ek2_datum = timezone.now() if self.ek2 is not None else None
                if felder is not None:
                    kwargs["update_fields"] = [*felder, "ek2_datum"]
        super().save(*args, **kwargs)

    class Meta:
        verbose_name = "Artikeldaten pro Mandant"
        verbose_name_plural = "Artikeldaten pro Mandant"
        constraints = [models.UniqueConstraint(fields=["artikel", "mandant"], name="artikel_mandant_eindeutig")]


MAX_BILDER = 10
MAX_BILD_BYTES = 10 * 1024 * 1024
BILD_FORMATE = {"JPEG": ".jpg", "PNG": ".png", "WEBP": ".webp"}
# GIF wird angenommen und als JPG gespeichert (Entscheidung 03.12.2026); im Shop und in der Vorschau gibt es nur die Formate oben
ANNAHME_FORMATE = {*BILD_FORMATE, "GIF"}
MIN_BILD_KANTE = 800  # Empfehlung (Entscheidung 03.12.2026): längere Seite ≥ 800 px; kleinere werden übernommen, aber gemeldet


def bild_speicherbar(name, daten: bytes):
    """(Daten, Dateiname) zum Speichern: ein GIF (auch eines mit falscher Endung) wird JPG – erstes Bild, Transparenz auf Weiß."""
    if not daten.startswith((b"GIF87a", b"GIF89a")):
        return daten, name
    from io import BytesIO

    from PIL import Image
    with Image.open(BytesIO(daten)) as roh:
        roh.seek(0)
        rgba = roh.convert("RGBA")
    bild = Image.new("RGB", rgba.size, (255, 255, 255))
    bild.paste(rgba, mask=rgba.getchannel("A"))
    puffer = BytesIO()
    bild.save(puffer, "JPEG", quality=90)
    return puffer.getvalue(), os.path.splitext(name)[0] + ".jpg"


def bild_zu_klein(breite, hoehe) -> bool:
    return max(breite, hoehe) < MIN_BILD_KANTE
VORSCHAU_KANTE = 320  # längste Kante der Vorschaubilder in Pixel


def _endung(dateiname, vorgabe=".jpg"):
    ende = os.path.splitext(dateiname)[1].lower()
    return ende if ende in (".jpg", ".jpeg", ".png", ".webp") else vorgabe


def bild_pfad(instanz, dateiname):
    """Eindeutiger Dateiname unter MEDIA_ROOT/artikel/<artikel-id>/."""
    return f"artikel/{instanz.artikel_id}/{uuid.uuid4().hex}{_endung(dateiname)}"


def vorschau_pfad(instanz, dateiname):
    return f"artikel/{instanz.artikel_id}/vorschau/{uuid.uuid4().hex}{_endung(dateiname)}"


class ArtikelBild(Zeitstempel):
    """Bis zu zehn Bilder je Artikel (gemeinsame Stammdaten, mandantenübergreifend). Position 1 ist das Hauptbild;
    Reihenfolge und Hauptbild sind die Grundlage für die spätere Übertragung an die Shops."""

    artikel = models.ForeignKey(Artikel, on_delete=models.CASCADE, related_name="bilder")
    bild = models.ImageField("Bild", upload_to=bild_pfad, max_length=255)
    vorschau = models.ImageField("Vorschaubild", upload_to=vorschau_pfad, max_length=255, blank=True, editable=False)
    position = models.PositiveSmallIntegerField(
        "Position", default=1, validators=[MinValueValidator(1), MaxValueValidator(MAX_BILDER)],
        help_text="1 = Hauptbild")
    alt_text = models.CharField("Alt-Text", max_length=150, blank=True, help_text="Beschreibung für Shop und Suchmaschinen.")

    class Meta:
        verbose_name = "Artikelbild"
        verbose_name_plural = "Artikelbilder"
        ordering = ["position"]
        constraints = [models.UniqueConstraint(fields=["artikel", "position"], name="bildposition_eindeutig")]

    def save(self, *args, **kwargs):
        neu = self._state.adding
        super().save(*args, **kwargs)
        if neu and self.bild and not self.vorschau:
            try:
                self.vorschau_erzeugen()
            except (OSError, ValueError) as fehler:
                # Fehlende oder nicht lesbare Datei: Bild bleibt gespeichert, Vorschau fällt auf das Original zurück.
                logging.getLogger(__name__).warning("Keine Vorschau für %s erzeugt: %s", self.bild.name, fehler)

    @property
    def vorschau_url(self):
        """Verkleinertes Bild; ältere Bilder ohne Vorschau liefern das Original."""
        return (self.vorschau or self.bild).url

    def vorschau_erzeugen(self):
        from io import BytesIO

        from django.core.files.base import ContentFile
        from PIL import Image, ImageOps
        self.bild.open("rb")
        try:
            with Image.open(self.bild) as roh:
                bild = ImageOps.exif_transpose(roh)
                bild.thumbnail((VORSCHAU_KANTE, VORSCHAU_KANTE))
                transparent = bild.mode in ("RGBA", "LA") or "transparency" in bild.info
                bild = bild.convert("RGBA" if transparent else "RGB")
                puffer = BytesIO()
                bild.save(puffer, "PNG" if transparent else "JPEG", **({} if transparent else {"quality": 85}))
        finally:
            self.bild.close()
        self.vorschau.save("vorschau.png" if transparent else "vorschau.jpg", ContentFile(puffer.getvalue()), save=False)
        super().save(update_fields=["vorschau"])


@receiver(post_delete, sender=ArtikelBild)
def bild_dateien_entfernen(sender, instance, **kwargs):
    """Beim Löschen (auch über den Artikel) verschwinden Original und Vorschau von der Platte."""
    for datei in (instance.bild, instance.vorschau):
        if datei:
            datei.delete(save=False)


class ArtikelLieferant(Zeitstempel):
    """Welcher Lieferant führt den Artikel – aus Preisliste, verknüpft über Herstellernummer."""

    artikel = models.ForeignKey(Artikel, on_delete=models.CASCADE, related_name="lieferanten")
    lieferant = models.ForeignKey(Lieferant, on_delete=models.PROTECT, related_name="artikel")
    bestellnummer = models.CharField("Bestellnummer des Lieferanten", max_length=100)
    ek = models.DecimalField("EK netto", null=True, blank=True, **EK_GELD)
    bestand = models.IntegerField("Bestand beim Lieferanten", null=True, blank=True)
    lieferzeit_tage = models.PositiveSmallIntegerField("Lieferzeit (Tage)", null=True, blank=True)
    preisliste = models.CharField("aus Preisliste", max_length=150, blank=True)
    aktualisiert_am = models.DateTimeField("Preisliste eingelesen am", null=True, blank=True)

    class Meta:
        verbose_name = "Lieferant zum Artikel"
        verbose_name_plural = "Lieferanten zum Artikel"
        ordering = ["ek"]
        constraints = [models.UniqueConstraint(fields=["lieferant", "bestellnummer"], name="lieferant_bestellnr_eindeutig")]

    def __str__(self):
        return f"{self.lieferant.name1}: {self.bestellnummer}"


def keine_leistung(artikel):
    """Leistungen (Typ L) sind keine Ware: kein Lager, keine Bestellung, kein Wareneingang."""
    if artikel.typ == Artikeltyp.L:
        raise ValueError(f"{artikel.nummer} ist eine Leistung – dafür gibt es weder Lagerbestand noch Bestellung oder Wareneingang.")


def _ek_quelle(artikel, mit_kosten=True):
    """(EK, Quelle): maßgebend ist der Import-EK – erst der übernommene (Zeitplan „Günstigster EK“, Preis-Assistent), sonst der
    günstigste EK aus den Lieferantenpreislisten; der Wareneingang ändert den EK nicht (README 18). Ohne Import gilt der
    eingetragene EK-Preis (manuell), erst danach ein alter Wareneingangs-EK (Altdaten ohne Preisliste); bei Gruppenartikeln
    (Typ G) die Summe der Komponenten, bei Leistungen (Typ L) die eingetragenen Kosten.
    mit_kosten=False lässt Leistungskosten weg: Sie zählen für die Marge, aber nicht als Grundlage für Aufschläge."""
    if artikel.typ == Artikeltyp.L:
        return (artikel.kosten, "Kosten der Leistung") if artikel.kosten is not None else (None, "")
    if artikel.typ == Artikeltyp.G and artikel.pk:
        summe, quellen = Decimal("0"), set()
        for k in artikel.komponenten.select_related("komponente", "preislistenartikel"):
            if k.preislistenartikel_id:  # Komplettsystem: EK aus der Preisliste
                summe += k.preislistenartikel.ek * k.menge
                quellen.add("Preisliste")
                continue
            if k.komponente.typ == Artikeltyp.L and (k.komponente.kosten is None or not mit_kosten):  # zählt mit 0 € EK
                quellen.add("Leistung")
                continue
            ek, quelle = _ek_quelle(k.komponente)
            if ek is None:
                return None, ""
            summe += ek * k.menge
            quellen.add(quelle)
        if not quellen:
            return None, ""
        return summe, "Summe der Komponenten"
    return _mit_sonder_ek(artikel, _ek_quelle_ohne_sonder(artikel))


SONDER_EK = "Sonder-EK"


def sonder_ek_gilt(artikel, heute=None, bestand=None) -> bool:
    """Gilt der Sonder-EK (günstigerer Fremdeinkauf, Entscheidung des Nutzers 10.12.2026)? Nur mit Betrag > 0, ab „gültig von“;
    mit „gültig bis“ bis einschließlich diesem Tag, ohne Enddatum solange Bestand da ist (über alle Mandanten).
    bestand: schon bekannt (spart die Abfrage in Listen)."""
    if not artikel.sonder_ek or artikel.sonder_ek <= 0:
        return False
    from django.utils import timezone
    heute = heute or timezone.localdate()
    if artikel.sonder_ek_von and heute < artikel.sonder_ek_von:
        return False
    if artikel.sonder_ek_bis:
        return heute <= artikel.sonder_ek_bis
    if bestand is None:
        if not artikel.pk:
            return False
        from apps.lager.models import Lagerbewegung
        bestand = Lagerbewegung.objects.filter(artikel_id=artikel.pk).aggregate(s=models.Sum("menge"))["s"] or 0
    return bestand > 0


def _mit_sonder_ek(artikel, basis, bestand=None):
    """Ein gültiger Sonder-EK ersetzt den EK nur, wenn er günstiger ist (oder sonst kein EK da ist); läuft er ab, gilt wieder
    der Preislisten- bzw. manuelle EK."""
    if artikel.typ != Artikeltyp.A or not sonder_ek_gilt(artikel, bestand=bestand):
        return basis
    if basis[0] is None or artikel.sonder_ek < basis[0]:
        return artikel.sonder_ek, SONDER_EK
    return basis


def sonder_ek_hinweis(artikel) -> str:
    """Kurzer Text zum Sonder-EK für Maske und Artikelseite (leer ohne Sonder-EK)."""
    if not artikel.sonder_ek:
        return ""
    from django.utils import formats
    betrag = formats.number_format(artikel.sonder_ek, 2, use_l10n=True)
    if artikel.sonder_ek_bis:
        zeit = f"bis {formats.date_format(artikel.sonder_ek_bis, 'd.m.Y')}"
    else:
        zeit = "solange Bestand da ist"
    if not sonder_ek_gilt(artikel):
        return f"Sonder-EK {betrag} € gilt nicht (abgelaufen, noch nicht begonnen oder kein Bestand)."
    basis = _ek_quelle_ohne_sonder(artikel)[0]
    if basis is not None and artikel.sonder_ek >= basis:
        return f"Sonder-EK {betrag} € zählt nicht: nicht günstiger als der EK {formats.number_format(basis, 2, use_l10n=True)} €."
    return f"Sonder-EK {betrag} € gilt {zeit}."


def guenstigster_ek_hinweis(artikel) -> str:
    """Woher der günstigste Preislisten-EK stammt (Wunsch des Nutzers 10.12.2026): Lieferant, Bestellnummer, EK und wann die
    Preisliste zuletzt eingelesen wurde. Dazu der Tag der letzten Preis- bzw. Bestandsänderung dieser Zeile. Leer ohne
    Preislisten-EK."""
    if artikel.typ != Artikeltyp.A or not artikel.pk:
        return ""
    al = artikel.lieferanten.filter(ek__gt=0).select_related("lieferant").order_by("ek", "pk").first()
    if al is None:
        return ""
    from django.utils import formats, timezone

    from apps.einkauf.models import Preislistenprofil
    profile = Preislistenprofil.objects.filter(lieferant=al.lieferant_id, letzter_lauf__isnull=False)
    profil = profile.filter(name=al.preisliste).first() or profile.order_by("-letzter_lauf").first()

    def zeit(wert, muster="d.m.Y H:i"):
        return formats.date_format(timezone.localtime(wert), muster)
    text = (f"Günstigster Preislisten-EK: {formats.number_format(al.ek, 2, use_l10n=True)} € bei "
            f"{al.lieferant.kurzname or al.lieferant.name1}, Bestell-Nr. {al.bestellnummer}")
    if profil is not None:
        text += f", Preisliste „{profil.name}“ zuletzt eingelesen am {zeit(profil.letzter_lauf)}"
    if al.aktualisiert_am:
        text += f" (Preis bzw. Bestand zuletzt geändert am {zeit(al.aktualisiert_am, 'd.m.Y')})"
    return text + "."


def _ek_quelle_ohne_sonder(artikel):
    """EK eines Lagerartikels ohne Sonder-EK (siehe _ek_quelle)."""
    if _uebernommener_ek(artikel):  # vom Zeitplan „Günstigster EK“ bzw. Preis-Assistenten übernommen (Altdaten: Mention)
        quelle = "Preisimport" if artikel.ek_herkunft == EkHerkunft.IMPORT else "Durchschnitts-EK"
        return artikel.durchschnitts_ek, quelle  # ohne bekannte Herkunft (z. B. aus Mention übernommen) neutral benannt
    if artikel.pk:
        al = artikel.lieferanten.filter(ek__gt=0).order_by("ek").select_related("lieferant").first()
        if al:
            return al.ek, f"Preisliste {al.lieferant.name1}"
    return _ek_ohne_import(artikel)


def _uebernommener_ek(artikel):
    """Übernommener Import-EK; ein alter Ø-EK aus dem Wareneingang zählt nicht dazu, er ist nur noch letzter Ersatz."""
    return bool(artikel.durchschnitts_ek) and artikel.ek_herkunft != EkHerkunft.WARENEINGANG


def _ek_ohne_import(artikel):
    if artikel.ek_manuell is not None:
        return artikel.ek_manuell, "manuell"
    if artikel.durchschnitts_ek:  # Altdaten: Ø-EK aus einem Wareneingang vor der Regel „Import-EK ist maßgebend“
        return artikel.durchschnitts_ek, "Wareneingang"
    return None, ""


def ek_ohne_import(artikel, quelle, in_preisliste=None) -> str:
    """Hinweis, wenn der EK eines A-Artikels nicht über den Preisimport aktualisiert wird – dann zeigen Liste, Detail und Maske ihn
    rot (Wunsch des Nutzers 02.12.2026); sonst "". Betroffen: manueller EK, alter Wareneingangs-EK und ein übernommener Import-
    bzw. Mention-EK, dessen Artikel in keiner Lieferanten-Preisliste mehr steht (der Zeitplan „Günstigster EK“ findet ihn nicht).
    in_preisliste: schon bekannt, ob der Artikel einen Preislisten-EK hat (spart die Abfrage in Listen)."""
    if artikel.typ != Artikeltyp.A or not quelle:
        return ""
    if artikel.ohne_lieferantenupdate:  # bewusst ohne Lieferantenpreise (z. B. Windows, Office): kein Warnrot (Wunsch 06.12.2026)
        return ""
    if artikel.nicht_aktiv:  # erledigter Artikel: kein Warnrot, außer er steckt noch in einem aktiven Gruppenartikel (Entscheidung 08.12.2026)
        from apps.einkauf.ohne_quelle import in_aktiver_gruppe
        if not in_aktiver_gruppe(artikel):
            return ""
    if quelle in ("manuell", "Wareneingang"):
        return f"EK wird nicht über den Preisimport aktualisiert ({quelle})."
    if quelle in ("Preisimport", "Durchschnitts-EK"):
        if in_preisliste is None:
            in_preisliste = artikel.pk is not None and artikel.lieferanten.filter(ek__gt=0).exists()
        if not in_preisliste:
            return "EK wird nicht mehr aktualisiert: Der Artikel steht in keiner Lieferanten-Preisliste."
    return ""


def in_preislisten(artikel_ids) -> set:
    """IDs der Artikel mit einem Preislisten-EK (für ek_ohne_import in Listen)."""
    return set(ArtikelLieferant.objects.filter(artikel_id__in=list(artikel_ids), ek__gt=0).values_list("artikel_id", flat=True))


def preisliste_stand(artikel_ids) -> dict:
    """{Artikel-ID: zuletzt eingelesen am (oder None)} für alle Artikel mit einem Preislisten-EK – die Schlüssel sind dieselben wie
    bei in_preislisten, so reicht eine Abfrage für den roten EK und die Spalte „Update“."""
    from django.db.models import Max
    return dict(ArtikelLieferant.objects.filter(artikel_id__in=list(artikel_ids), ek__gt=0).values("artikel_id")
                .annotate(m=Max("aktualisiert_am")).values_list("artikel_id", "m"))


def ek_stand(artikel, stand: dict):
    """Wann der EK zuletzt aktualisiert wurde (Spalte „Update“ in Artikel & Bestand, Wunsch des Nutzers 03.12.2026): bei Artikeln
    in einer Lieferanten-Preisliste das letzte Einlesen der Preisliste, sonst die letzte EK-Änderung (manuell, Import)."""
    return stand.get(artikel.pk) or artikel.ek_geaendert_am


def ek_je_artikel(artikel_liste):
    """{pk: (EK, Quelle)} für eine Artikelliste mit einer Abfrage für die Preislisten (Typ A); Gruppen und Leistungen einzeln."""
    artikel_liste = list(artikel_liste)
    guenstigst = {}
    for al in ArtikelLieferant.objects.filter(artikel__in=[a.pk for a in artikel_liste if a.typ == Artikeltyp.A], ek__gt=0) \
            .select_related("lieferant").order_by("artikel_id", "ek"):
        guenstigst.setdefault(al.artikel_id, al)
    bestaende = {}  # Sonder-EK ohne Enddatum gilt nur mit Bestand: eine Abfrage für alle betroffenen Artikel
    offen = [a.pk for a in artikel_liste if a.typ == Artikeltyp.A and a.sonder_ek and not a.sonder_ek_bis]
    if offen:
        from apps.lager.models import Lagerbewegung
        bestaende = dict(Lagerbewegung.objects.filter(artikel_id__in=offen).values("artikel_id").annotate(s=models.Sum("menge"))
                         .values_list("artikel_id", "s"))
    ergebnis = {}
    for a in artikel_liste:
        if a.typ != Artikeltyp.A:
            ergebnis[a.pk] = _ek_quelle(a)
            continue
        if _uebernommener_ek(a):
            basis = _ek_quelle_ohne_sonder(a)
        elif a.pk in guenstigst:
            basis = (guenstigst[a.pk].ek, f"Preisliste {guenstigst[a.pk].lieferant.name1}")
        else:
            basis = _ek_ohne_import(a)
        ergebnis[a.pk] = _mit_sonder_ek(a, basis, bestand=bestaende.get(a.pk) or 0)
    return ergebnis


def vk_unter_ek(artikel, ek) -> list:
    """Stufen (1–3), deren fester VK unter dem gültigen EK liegt (Wunsch des Nutzers 10.12.2026). Der feste VK gilt je
    Preiseinheit, der EK je Stück; ein VK aus EK + Aufschlag folgt dem EK und zählt nicht."""
    if artikel.typ != Artikeltyp.A or ek is None or ek <= 0:
        return []
    einheit = Decimal(artikel.preiseinheit or 1)
    return [s for s in (1, 2, 3) if getattr(artikel, f"vk{s}") is not None and getattr(artikel, f"vk{s}") / einheit < ek]


def vk_unter_ek_text(artikel, ek, stufen) -> str:
    from django.utils import formats
    if not stufen:
        return ""
    namen = ", ".join(f"VK{s}" for s in stufen)
    return (f"Fester {namen} unter dem EK {formats.number_format(ek, 2, use_l10n=True)} € – Verkauf mit Verlust. "
            "VK anpassen, auf Aufschlag umstellen oder einen günstigeren Fremdeinkauf als Sonder-EK eintragen.")


class GruppenKomponente(Zeitstempel):
    """Standardzusammensetzung eines G-Artikels (Gruppe); im Beleg frei änderbar.
    Entweder ein eigener Artikel (A, L) oder – nur bei Komplettsystemen aus einer Systemvorlage – ein Preislistenartikel (P)
    (Entscheidung des Nutzers 11.12.2026: Systeme direkt aus P-Komponenten, ohne vorher A-Artikel anzulegen)."""

    gruppe = models.ForeignKey(Artikel, on_delete=models.CASCADE, related_name="komponenten",
                               limit_choices_to={"typ": Artikeltyp.G})
    komponente = models.ForeignKey(Artikel, on_delete=models.PROTECT, related_name="in_gruppen", null=True, blank=True)
    preislistenartikel = models.ForeignKey("Preislistenartikel", on_delete=models.CASCADE, related_name="in_gruppen",
                                           null=True, blank=True, verbose_name="Preislistenartikel (P)")
    platz = models.ForeignKey("Systemplatz", on_delete=models.SET_NULL, null=True, blank=True, related_name="komponenten",
                              verbose_name="Platz der Systemvorlage")
    menge = models.DecimalField("Menge", max_digits=10, decimal_places=3, default=Decimal("1"))
    reihenfolge = models.PositiveIntegerField("Reihenfolge", default=0,
                                              help_text="Reihenfolge wie in der Artikelmaske gewählt bzw. verschoben; gilt auch für die Unterpositionen im Beleg.")

    class Meta:
        verbose_name = "Komponente"
        verbose_name_plural = "Komponenten"
        ordering = ["reihenfolge", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["gruppe", "komponente"], name="gruppenkomponente_eindeutig"),
            models.UniqueConstraint(fields=["gruppe", "preislistenartikel"], name="gruppenkomponente_p_eindeutig"),
            models.CheckConstraint(condition=models.Q(komponente__isnull=False, preislistenartikel__isnull=True)
                                   | models.Q(komponente__isnull=True, preislistenartikel__isnull=False),
                                   name="gruppenkomponente_artikel_oder_p"),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError
        if self.gruppe_id and self.gruppe.typ != Artikeltyp.G:
            raise ValidationError("Komponenten gibt es nur bei Artikeln vom Typ G.")
        if bool(self.komponente_id) == bool(self.preislistenartikel_id):
            raise ValidationError("Bitte entweder einen Artikel oder einen Preislistenartikel wählen.")
        if self.komponente_id and self.komponente.typ == Artikeltyp.G:
            raise ValidationError("Eine Gruppe darf keine weitere Gruppe enthalten.")

    @property
    def ist_p(self) -> bool:
        return bool(self.preislistenartikel_id)

    @property
    def nummer(self) -> str:
        return self.preislistenartikel.nummer if self.ist_p else self.komponente.nummer

    @property
    def bezeichnung(self) -> str:
        return self.preislistenartikel.bezeichnung if self.ist_p else self.komponente.bezeichnung

    @property
    def typ(self) -> str:
        return "P" if self.ist_p else self.komponente.typ

    def __str__(self):
        return f"{self.gruppe.nummer}: {self.menge:f} × {self.nummer}"


class PreisVorgabe(models.Model):
    """Globale Aufschläge auf den EK je Preisstufe (gelten, wenn weder Artikel noch Kategorie einen eigenen haben)."""

    aufschlag_vk1 = models.DecimalField("Aufschlag VK1 %", max_digits=6, decimal_places=2, null=True, blank=True)
    aufschlag_vk2 = models.DecimalField("Aufschlag VK2 %", max_digits=6, decimal_places=2, null=True, blank=True)
    aufschlag_vk3 = models.DecimalField("Aufschlag VK3 %", max_digits=6, decimal_places=2, null=True, blank=True)
    rundung_99 = models.BooleanField("VK auf ,99 aufrunden", default=False, help_text="Aus: kaufmännisch auf 2 Nachkommastellen.")
    mindest_rohertrag = models.DecimalField(  # Wunsch des Nutzers 02.12.2026: Kleinteile nicht für Cent-Beträge verkaufen
        "Mindest-Rohertrag €", max_digits=8, decimal_places=2, default=Decimal("3"),
        help_text="Der VK aus EK + Aufschlag liegt mindestens so viel netto über dem EK (je Preiseinheit, vor der ,99-Rundung). 0 = aus. "
                  "Feste VK sind davon nicht betroffen.")
    # Schutzgrenzen (Issue 12, Schritt 2), alle in Prozent
    we_abweichung_prozent = models.DecimalField(
        "Wareneingang: Rückfrage ab Abweichung %", max_digits=6, decimal_places=2, default=50,
        help_text="Weicht der Wareneingangspreis um mehr als das vom Ø-EK bzw. Import-EK ab, kommt vor dem Buchen eine Rückfrage.")
    import_quarantaene_anteil = models.DecimalField(
        "Import-Quarantäne: Anteil Artikel %", max_digits=6, decimal_places=2, default=20,
        help_text="Ändern sich mehr als so viele Artikel eines Imports …")
    import_quarantaene_aenderung = models.DecimalField(
        "Import-Quarantäne: Preisänderung %", max_digits=6, decimal_places=2, default=30,
        help_text="… um mehr als diesen Wert, wird der gesamte Import zurückgehalten.")
    import_einzel_prozent = models.DecimalField(
        "Import: Einzelartikel zur Prüfung ab %", max_digits=6, decimal_places=2, default=50,
        help_text="Weicht ein Preis um mehr als das vom bisherigen Preis ab, wird er nicht übernommen, sondern in die Prüfliste gestellt.")

    # Preis-Radar (Issue 12, Schritt 3)
    radar_preisverfall_faktor = models.DecimalField(
        "Radar: Preisverfall-Faktor", max_digits=5, decimal_places=2, default=Decimal("0.85"),
        help_text="Preisverfall, wenn der Import-EK unter Ø-EK × diesem Faktor liegt.")
    radar_ek2_abweichung = models.DecimalField(
        "Radar: EK2-Abweichung %", max_digits=6, decimal_places=2, default=20,
        help_text="Hinweis, wenn Import-EK bzw. Wareneingang um mehr als das von EK2 abweichen.")
    radar_ek2_alter_tage = models.PositiveIntegerField("Radar: EK2 prüfen nach Tagen", default=180)
    radar_ignorieren_prozent = models.DecimalField(
        "Radar: Ignorieren unter %", max_digits=6, decimal_places=2, default=3,
        help_text="Differenzen unter diesem Prozentsatz der Vergleichsbasis werden nicht gemeldet.")
    radar_ignorieren_euro = models.DecimalField(
        "Radar: Ignorieren unter €", max_digits=8, decimal_places=2, default=Decimal("0.50"),
        help_text="Differenzen je Stück unter diesem Betrag werden nicht gemeldet.")

    class Meta:
        verbose_name = "Globale Preisvorgabe"
        verbose_name_plural = "Globale Preisvorgabe"

    def save(self, *args, **kwargs):
        if not self.pk and PreisVorgabe.objects.exists():
            raise ValueError("Es gibt nur eine globale Preisvorgabe – bitte die vorhandene bearbeiten.")
        super().save(*args, **kwargs)

    def __str__(self):
        return "Globale Aufschläge"


class Kundenpreis(Zeitstempel):
    """Sonderpreis (netto) eines Kunden für einen Artikel, optional befristet."""

    kunde = models.ForeignKey(Kunde, on_delete=models.CASCADE, related_name="sonderpreise")
    artikel = models.ForeignKey(Artikel, on_delete=models.CASCADE, related_name="kundenpreise")
    preis = models.DecimalField("Preis netto", **GELD)
    gueltig_ab = models.DateField("gültig ab", null=True, blank=True)
    gueltig_bis = models.DateField("gültig bis", null=True, blank=True)
    bemerkung = models.CharField("Bemerkung", max_length=200, blank=True)

    class Meta:
        verbose_name = "Kundensonderpreis"
        verbose_name_plural = "Kundensonderpreise"
        ordering = ["kunde", "artikel"]
        constraints = [models.UniqueConstraint(fields=["kunde", "artikel"], name="kundenpreis_eindeutig")]

    def __str__(self):
        return f"{self.kunde.nummer} / {self.artikel.nummer}: {self.preis}"


class Preislistenartikel(models.Model):
    """Artikel aus den Preislisten der Lieferanten (Typ P) – eigene Tabelle, getrennt von den eigenen Artikeln (Typ A).
    Alle Preislistenimporte landen hier; der Lieferant steht dabei, damit API, Kosatec, Ingram usw. unterscheidbar sind.
    Beim ersten Wareneingang entsteht daraus ein eigener Artikel (Typ A), der hier verknüpft wird."""

    lieferant = models.ForeignKey(Lieferant, on_delete=models.PROTECT, related_name="preislistenartikel")
    bestellnummer = models.CharField("Bestellnummer des Lieferanten (SKU)", max_length=100)
    herstellernummer = models.CharField("Herstellernummer (MSKU)", max_length=100, blank=True, db_index=True)
    ean = models.CharField("EAN", max_length=14, blank=True, db_index=True)
    bezeichnung = models.CharField("Bezeichnung", max_length=255)
    hersteller = models.CharField("Hersteller", max_length=150, blank=True)
    kategorie = models.CharField("Kategorie des Lieferanten", max_length=150, blank=True)
    ek = models.DecimalField("EK netto", **EK_GELD)
    bestand = models.IntegerField("Bestand beim Lieferanten", null=True, blank=True)
    lieferzeit_tage = models.PositiveSmallIntegerField("Lieferzeit (Tage)", null=True, blank=True)
    gewicht_kg = models.DecimalField("Gewicht (kg)", max_digits=9, decimal_places=3, null=True, blank=True)
    laenge_cm = models.DecimalField("Länge (cm)", max_digits=8, decimal_places=2, null=True, blank=True)
    breite_cm = models.DecimalField("Breite (cm)", max_digits=8, decimal_places=2, null=True, blank=True)
    hoehe_cm = models.DecimalField("Höhe (cm)", max_digits=8, decimal_places=2, null=True, blank=True)
    artikel = models.ForeignKey(Artikel, on_delete=models.SET_NULL, null=True, blank=True, related_name="preislisteneintraege",
                                verbose_name="verknüpfter eigener Artikel")
    preisliste = models.CharField("aus Preisliste", max_length=150, blank=True)
    aktualisiert_am = models.DateTimeField("zuletzt aktualisiert", null=True, blank=True)

    class Meta:
        verbose_name = "Preislistenartikel"
        verbose_name_plural = "Preislistenartikel"
        ordering = ["lieferant_id", "bezeichnung"]
        constraints = [models.UniqueConstraint(fields=["lieferant", "bestellnummer"], name="preislistenartikel_eindeutig")]
        indexes = [models.Index(fields=["bezeichnung"]), models.Index(fields=["lieferant", "bezeichnung"], name="pla_lieferant_bez_idx")]

    def __str__(self):
        return f"[{self.lieferant.kurz}] {self.herstellernummer or self.bestellnummer} – {self.bezeichnung}"

    @property
    def nummer(self) -> str:
        """Nummer für die Anzeige: MSKU, sonst Bestellnummer des Lieferanten."""
        return self.herstellernummer or self.bestellnummer


def preislistenbild_pfad(instanz, dateiname):
    return f"preislistenbilder/{uuid.uuid4().hex}.jpg"


class PreislistenBild(Zeitstempel):
    """Bild zu einem Preislistenartikel (Typ P) für die Angebotsmail (Wunsch des Nutzers 28.12.2026). Es hängt am Produkt
    (Hersteller + Herstellernummer), nicht an der Preislistenzeile: So gilt es für alle Lieferanten und übersteht jeden Import."""

    class Quelle(models.TextChoices):
        ICECAT = "I", "Icecat"
        ARTIKEL = "A", "eigener Artikel"
        HAND = "H", "von Hand"

    schluessel = models.CharField(max_length=64, unique=True, editable=False,
                                  help_text="Prüfsumme aus Hersteller und Herstellernummer: MariaDB hielte „ä“ und „a“ sonst für gleich")
    produkt = models.CharField("Produkt", max_length=255, blank=True)
    bild = models.ImageField("Bild", upload_to=preislistenbild_pfad, max_length=255)
    quelle = models.CharField("Herkunft", max_length=1, choices=Quelle.choices, default=Quelle.HAND)
    mitsenden = models.BooleanField("beim Angebot mitsenden", default=True)

    class Meta:
        verbose_name = "Preislistenbild"
        verbose_name_plural = "Preislistenbilder"

    def __str__(self):
        return self.produkt or self.schluessel

    @staticmethod
    def pruefsumme(text: str) -> str:
        return hashlib.sha256(text.encode()).hexdigest()

    @classmethod
    def schluessel_von(cls, eintrag) -> str:
        """Ohne Hersteller oder Herstellernummer gilt das Bild nur für diese Bestellnummer des Lieferanten."""
        hersteller, nummer = eintrag.hersteller.strip().casefold(), eintrag.herstellernummer.strip().casefold()
        if hersteller and nummer:
            return cls.pruefsumme(f"{hersteller}|{nummer}")
        return cls.pruefsumme(f"#{eintrag.lieferant_id}|{eintrag.bestellnummer.strip().casefold()}")

    @classmethod
    def zu(cls, eintrag):
        return cls.objects.filter(schluessel=cls.schluessel_von(eintrag)).first()


@receiver(post_delete, sender=PreislistenBild)
def preislistenbild_datei_entfernen(sender, instance, **kwargs):
    if instance.bild:
        instance.bild.delete(save=False)


# ---------------------------------------------------------------------------
# Komplettsysteme aus Preislistenartikeln (Entscheidung des Nutzers 11.12.2026, Version 0.62.0)
# ---------------------------------------------------------------------------

def _zeilen_liste(text: str) -> list:
    return [z.strip() for z in (text or "").splitlines() if z.strip()]


class Systemvorlage(Zeitstempel):
    """Kriterien eines PC-Systems (z. B. „Einsteiger AMD“): WaWOK stellt daraus einen G-Artikel aus Preislistenartikeln (P) zusammen
    und tauscht Komponenten aus, sobald sie nicht mehr lieferbar sind (apps/stammdaten/systeme.py)."""

    class Preisart(models.TextChoices):
        AUFSCHLAG = "aufschlag", "Aufschlag % auf den EK"
        MARGE = "marge", "Marge % vom VK"
        PAUSCHAL = "pauschal", "Pauschal € auf den EK"

    name = models.CharField("Name", max_length=100, unique=True, help_text="z. B. „Einsteiger AMD“")
    aktiv = models.BooleanField("aktiv", default=True, help_text="Aus: wird nicht mehr zusammengestellt, der Artikel geht offline.")
    im_shop = models.BooleanField("im Shop anbieten", default=False,
                                  help_text="Der Systemartikel ist online, solange er vollständig und lieferbar ist.")
    artikel = models.OneToOneField(Artikel, on_delete=models.PROTECT, null=True, blank=True, related_name="systemvorlage",
                                   verbose_name="Systemartikel (Typ G)", limit_choices_to={"typ": Artikeltyp.G},
                                   help_text="Leer = wird beim ersten Zusammenstellen mit der nächsten G-Nummer angelegt.")
    kategorie = models.ForeignKey(Kategorie, on_delete=models.PROTECT, null=True, blank=True, related_name="systemvorlagen",
                                  verbose_name="Kategorie des Systemartikels")
    namensmuster = models.CharField(
        "Bezeichnung (Muster)", max_length=255, default="{name}: {CPU} / {RAM} / {SSD} / {GPU} / {OS}",
        help_text="Platzhalter: {name} und die Plätze {GEHAEUSE} {NETZTEIL} {MAINBOARD} {CPU} {KUEHLER} {RAM} {SSD} {GPU} {OS} {OFFICE}. "
                  "Ein Platz steht mit dem Anfang seiner Bezeichnung (bis zum ersten Komma) drin, mit _KURZ als Kurzform ({CPU_KURZ} = „AMD Ryzen 5 5500“, "
                  "{RAM_KURZ} = „DDR4 16GB“, {SSD_KURZ} = „SSD 500GB“, {GPU_KURZ} = „RTX 5060 8GB“, {OS_KURZ} = „Win 11 Pro“, {OFFICE_KURZ} = „Office“); "
                  "leere Platzhalter entfallen samt Trenner.")
    preisart = models.CharField("Preisbildung", max_length=10, choices=Preisart.choices, default=Preisart.AUFSCHLAG)
    preiswert = models.DecimalField("Wert", max_digits=10, decimal_places=2, default=Decimal("15"),
                                    help_text="Prozent bzw. Euro netto, je nach Preisbildung; gilt auf die Summe der Komponenten-EK.")
    # eigener Aufschlag je Preisstufe statt der Preisbildung (Wunsch des Nutzers 23.12.2026); leer = Preisbildung
    aufschlag_vk1 = models.DecimalField("eigener Aufschlag VK1 %", max_digits=6, decimal_places=2, null=True, blank=True,
                                       validators=[MinValueValidator(0)], help_text="Leer = Preisbildung oben.")
    aufschlag_vk2 = models.DecimalField("eigener Aufschlag VK2 %", max_digits=6, decimal_places=2, null=True, blank=True,
                                       validators=[MinValueValidator(0)])
    aufschlag_vk3 = models.DecimalField("eigener Aufschlag VK3 %", max_digits=6, decimal_places=2, null=True, blank=True,
                                       validators=[MinValueValidator(0)])
    montage = models.ForeignKey(Artikel, on_delete=models.PROTECT, null=True, blank=True, related_name="montage_in_systemen",
                                verbose_name="Montage (Leistung)", limit_choices_to={"typ": Artikeltyp.L},
                                help_text="Wird als Komponente angehängt; ihr VK1 kommt auf den Preis, ihre Kosten zählen für die Marge.")
    ek_budget = models.DecimalField("EK-Budget gesamt netto", max_digits=12, decimal_places=2, null=True, blank=True,
                                    help_text="Liegt die Summe der Komponenten darüber, geht das System offline. Leer = ohne Grenze.")
    ein_lieferant = models.BooleanField("möglichst alles von einem Lieferanten", default=True,
                                        help_text="Wegen Versandkosten und gemeinsamer Lieferung; sonst günstigster EK je Teil.")
    lieferant = models.ForeignKey("Lieferant", on_delete=models.PROTECT, null=True, blank=True, related_name="systemvorlagen",
                                  verbose_name="nur Preisliste von",
                                  help_text="Gesetzt: alle Plätze nehmen nur Artikel aus der Preisliste dieses Lieferanten (z. B. API). "
                                            "Leer = alle Lieferanten.")
    vollstaendig = models.BooleanField("vollständig", default=False, editable=False)
    meldung = models.CharField("letzte Meldung", max_length=500, blank=True, editable=False)
    letzter_lauf = models.DateTimeField("zuletzt zusammengestellt", null=True, blank=True, editable=False)

    class Meta:
        verbose_name = "PC-System (Vorlage)"
        verbose_name_plural = "PC-Systeme (Vorlagen)"
        ordering = ["name"]

    def __str__(self):
        return self.name

    def clean(self):
        if self.preiswert is not None and self.preiswert < 0:
            raise ValidationError({"preiswert": "Der Wert darf nicht negativ sein."})
        if self.preisart == self.Preisart.MARGE and self.preiswert is not None and self.preiswert >= 100:
            raise ValidationError({"preiswert": "Die Marge muss unter 100 % liegen."})
        if self.artikel_id:  # ein vorhandener Gruppenartikel mit eigenen Komponenten würde überschrieben
            fremd = self.artikel.komponenten.filter(platz__isnull=True, preislistenartikel__isnull=True)
            if self.montage_id:
                fremd = fremd.exclude(komponente_id=self.montage_id)
            if fremd.exists() and not Systemvorlage.objects.filter(pk=self.pk, artikel_id=self.artikel_id).exists():
                raise ValidationError({"artikel": "Dieser Gruppenartikel hat schon eigene Komponenten. Bitte leer lassen "
                                                  "(WaWOK legt einen neuen an) oder einen Gruppenartikel ohne Komponenten wählen."})
        # Muster: nur bekannte Platzhalter, sonst stünde z. B. „{Ryzen 3}“ wörtlich in der Bezeichnung (Fall 25010, 14.12.2026)
        if "{" in (self.name or "") or "}" in (self.name or ""):
            raise ValidationError({"name": "Der Name ist reiner Text ohne Platzhalter; {CPU}, {OS} … gehören ins Feld „Bezeichnung (Muster)“."})
        erlaubt = ["name", *Systemplatz.Art.values, *(f"{a}_KURZ" for a in Systemplatz.Art.values)]
        unbekannt = [p for p in re.findall(r"\{([^{}]*)\}", self.namensmuster or "") if p not in erlaubt]
        if unbekannt:
            raise ValidationError({"namensmuster": (
                "Unbekannte Platzhalter: " + ", ".join("{" + p + "}" for p in unbekannt) + ". Erlaubt sind nur "
                + " ".join("{" + p + "}" for p in erlaubt) + " (genau so geschrieben); festen Text ohne geschweifte Klammern schreiben, "
                "z. B. „Home & Surf PC: {CPU} / {OS}“.")})


MAX_WAHL = 6  # höchstens 6 wählbare Gehäuse je System (Entscheidung des Nutzers 17.12.2026)


class Wahlliste(Zeitstempel):
    """Gehäuse, die der Kunde im Shop statt des Standardgehäuses wählen kann (Shopware-Varianten, Version 0.62.23).
    Eine Liste je Formfaktor (z. B. „Gehäuse ATX“, „Gehäuse mATX“), am Platz Gehäuse der Vorlage zugeordnet. Es zählen nur
    Gehäuse, die teurer als das Standardgehäuse sind (nur Aufpreise); Bild der Variante ist das Hauptbild des Gehäuseartikels."""

    name = models.CharField("Name", max_length=100, unique=True, help_text="z. B. „Gehäuse ATX“")
    artikel = models.ManyToManyField(Artikel, related_name="wahllisten", blank=True, limit_choices_to={"typ": Artikeltyp.A},
                                     verbose_name="Gehäuse (Lagerartikel, höchstens 6)",
                                     help_text="Eigene Gehäuseartikel mit Bild; EK und Bestand kommen aus ihren Preislisteneinträgen.")

    class Meta:
        verbose_name = "Gehäuseauswahl"
        verbose_name_plural = "Gehäuseauswahl (Shop-Varianten)"
        ordering = ["name"]

    def __str__(self):
        return self.name


class Systemplatz(Zeitstempel):
    """Ein Platz der Vorlage (Gehäuse, CPU …) mit den Kriterien, nach denen der Preislistenartikel gewählt wird."""

    class Art(models.TextChoices):
        GEHAEUSE = "GEHAEUSE", "Gehäuse"
        NETZTEIL = "NETZTEIL", "Netzteil"
        MAINBOARD = "MAINBOARD", "Mainboard"
        CPU = "CPU", "CPU"
        KUEHLER = "KUEHLER", "Kühler"
        RAM = "RAM", "Arbeitsspeicher"
        SSD = "SSD", "SSD M.2"
        GPU = "GPU", "Grafikkarte"
        OS = "OS", "Betriebssystem"
        OFFICE = "OFFICE", "Office/Software"
        SONSTIGES = "SONSTIGES", "Sonstiges"

    vorlage = models.ForeignKey(Systemvorlage, on_delete=models.CASCADE, related_name="plaetze")
    art = models.CharField("Platz", max_length=10, choices=Art.choices)
    aktiv = models.BooleanField("an", default=True, help_text="Aus: Platz bleibt leer (z. B. keine Grafikkarte beim Einsteiger).")
    menge = models.PositiveSmallIntegerField("Menge", default=1)
    reihenfolge = models.PositiveSmallIntegerField("Reihenfolge", default=0)
    lieferanten_kategorien = models.TextField(
        "Kategorien des Lieferanten", blank=True,
        help_text="Eine je Zeile; trifft, wenn die Kategorie in der Preisliste den Text enthält. Leer = alle.")
    stichwoerter = models.TextField("Pflicht-Stichwörter", blank=True,
                                    help_text="Eine je Zeile; alle müssen in der Bezeichnung stehen (z. B. „AM5“, „DDR5“).")
    ausschluss = models.TextField("Ausschluss-Stichwörter", blank=True,
                                  help_text="Eine je Zeile; Artikel mit einem dieser Wörter in der Bezeichnung kommen nicht in Frage.")
    hersteller = models.TextField("Hersteller", blank=True, help_text="Eine je Zeile, Name wie in der Preisliste. Leer = alle.")
    ek_min = models.DecimalField("EK ab (netto)", max_digits=12, decimal_places=2, null=True, blank=True)
    ek_max = models.DecimalField("EK bis (netto)", max_digits=12, decimal_places=2, null=True, blank=True)
    mindestbestand = models.PositiveIntegerField("Mindestbestand beim Lieferanten", default=5)
    fest = models.BooleanField("fest (nie tauschen)", default=False,
                               help_text="Der gewählte Artikel bleibt; fällt er aus, geht das System offline (z. B. Gehäuse wegen der Shopbilder).")
    artikel = models.ForeignKey(
        Artikel, on_delete=models.PROTECT, null=True, blank=True, related_name="systemplaetze", limit_choices_to={"typ": Artikeltyp.A},
        verbose_name="eigener Artikel (Typ A)",
        help_text="Für Software wie Windows oder Office: dieser Lagerartikel kommt immer in das System, die Kriterien gelten dann nicht.")
    wahlliste = models.ForeignKey(
        Wahlliste, on_delete=models.SET_NULL, null=True, blank=True, related_name="plaetze", verbose_name="Gehäuseauswahl im Shop",
        help_text="Nur beim Platz Gehäuse: Der Kunde kann im Shop eines dieser Gehäuse gegen Aufpreis wählen (Varianten).")

    class Meta:
        verbose_name = "Platz"
        verbose_name_plural = "Plätze"
        ordering = ["reihenfolge", "pk"]
        constraints = [models.UniqueConstraint(fields=["vorlage", "art"], name="systemplatz_art_eindeutig")]

    def __str__(self):
        return f"{self.vorlage}: {self.get_art_display()}"

    def clean(self):
        if self.ek_min is not None and self.ek_max is not None and self.ek_min > self.ek_max:
            raise ValidationError({"ek_max": "„EK bis“ muss mindestens „EK ab“ sein."})
        if not self.menge:
            raise ValidationError({"menge": "Die Menge muss mindestens 1 sein."})
        if self.artikel_id and self.artikel.typ != Artikeltyp.A:
            raise ValidationError({"artikel": "Nur Lagerartikel (Typ A)."})
        if self.wahlliste_id and self.art != self.Art.GEHAEUSE:
            raise ValidationError({"wahlliste": "Die Gehäuseauswahl gibt es nur beim Platz Gehäuse."})

    @property
    def kategorien_liste(self) -> list:
        return _zeilen_liste(self.lieferanten_kategorien)

    @property
    def stichwoerter_liste(self) -> list:
        return _zeilen_liste(self.stichwoerter)

    @property
    def ausschluss_liste(self) -> list:
        return _zeilen_liste(self.ausschluss)

    @property
    def hersteller_liste(self) -> list:
        return _zeilen_liste(self.hersteller)


class Systemwechsel(models.Model):
    """Protokoll: welche Komponente wann und warum getauscht wurde."""

    vorlage = models.ForeignKey(Systemvorlage, on_delete=models.CASCADE, related_name="wechsel")
    zeitpunkt = models.DateTimeField("Zeitpunkt", default=timezone.now)
    platz = models.CharField("Platz", max_length=40)
    alt = models.CharField("vorher", max_length=300, blank=True)
    neu = models.CharField("jetzt", max_length=300, blank=True)
    grund = models.CharField("Grund", max_length=200, blank=True)

    class Meta:
        verbose_name = "Wechsel"
        verbose_name_plural = "Wechsel (Protokoll)"
        ordering = ["-zeitpunkt", "-pk"]

    def __str__(self):
        return f"{self.vorlage} {self.platz}: {self.alt} → {self.neu}"


# ---------------------------------------------------------------------------
# Laufende Nummern der Stammdaten
# ---------------------------------------------------------------------------

class Stammnummer(models.Model):
    """Zähler für Nummern, die beide Mandanten teilen. Belegte Nummern werden übersprungen, auch eingetippte oder importierte."""

    class Art(models.TextChoices):
        ARTIKEL = "A", "Artikel (Typ A)"
        LEISTUNG = "L", "Leistungen (Typ L)"
        GRUPPE = "G", "Gruppenartikel (Typ G)"
        KUNDE = "K", "Kunden"
        LIEFERANT = "LF", "Lieferanten"

    HOECHSTWERT = 10 ** 18 - 1

    art = models.CharField("Art", max_length=2, choices=Art.choices, unique=True)
    letzte_nummer = models.PositiveBigIntegerField("zuletzt vergeben", default=0)

    class Meta:
        verbose_name = "Stammnummer"
        verbose_name_plural = "Stammnummern"

    def __str__(self):
        return f"{self.get_art_display()}: {self.letzte_nummer}"

    @classmethod
    def vorschlag(cls, art: str) -> str:
        """Nächste freie Nummer, ohne sie zu verbrauchen: Eine geöffnete und wieder abgebrochene Maske kostet keine Nummer."""
        modell = {cls.Art.KUNDE: Kunde, cls.Art.LIEFERANT: Lieferant}.get(art, Artikel)
        belegt = set(modell.objects.values_list("nummer", flat=True))
        zahl = (cls.objects.filter(art=art).values_list("letzte_nummer", flat=True).first() or 0) + 1
        while str(zahl) in belegt:
            zahl += 1
        return str(zahl)

    @classmethod
    def belegen(cls, art: str, nummer: str):
        """Vor dem Speichern aufrufen: Der Zähler rückt nur bei der vorgeschlagenen Nummer vor, eine eingetippte lässt ihn stehen."""
        with transaction.atomic():
            zaehler, _ = cls.objects.select_for_update().get_or_create(art=art)
            if str(nummer) == cls.vorschlag(art):
                zaehler.letzte_nummer = int(nummer)
                zaehler.save(update_fields=["letzte_nummer"])

    @classmethod
    def naechste(cls, art: str) -> str:
        """Vergibt sofort die nächste Nummer, für Abläufe ohne Maske."""
        with transaction.atomic():
            zaehler, _ = cls.objects.select_for_update().get_or_create(art=art)
            nummer = cls.vorschlag(art)
            zaehler.letzte_nummer = int(nummer)
            zaehler.save(update_fields=["letzte_nummer"])
        return nummer

    @classmethod
    def setzen(cls, art: str, naechste: int):
        if not 1 <= naechste <= cls.HOECHSTWERT:
            raise ValueError("Die Nummer muss größer als 0 und höchstens 18-stellig sein.")
        with transaction.atomic():
            zaehler, _ = cls.objects.select_for_update().get_or_create(art=art)
            zaehler.letzte_nummer = naechste - 1
            zaehler.save(update_fields=["letzte_nummer"])


# ---------------------------------------------------------------------------
# USt-ID-Prüfung
# ---------------------------------------------------------------------------

class UstIdPruefung(models.Model):
    """Nachweis einer Online-Prüfung mit den tatsächlich gesendeten Daten; bleibt erhalten, auch wenn Kunde oder Lieferant gelöscht wird."""

    ABGLEICH = {"A": "stimmt", "B": "weicht ab", "C": "nicht angefragt", "D": "vom EU-Land nicht mitgeteilt"}

    class Dienst(models.TextChoices):
        BZST = "bzst", "BZSt"
        VIES = "vies", "VIES"

    mandant = models.ForeignKey(Mandant, on_delete=models.PROTECT)
    kunde = models.ForeignKey(Kunde, on_delete=models.SET_NULL, null=True, blank=True, related_name="ust_pruefungen")
    lieferant = models.ForeignKey(Lieferant, on_delete=models.SET_NULL, null=True, blank=True, related_name="ust_pruefungen")
    zeitpunkt = models.DateTimeField("geprüft am", auto_now_add=True, db_index=True)
    benutzer = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    ust_id = models.CharField("USt-ID", max_length=20)
    anfragende_ust_id = models.CharField("eigene USt-ID", max_length=20, blank=True)
    firmenname = models.CharField("angefragter Name", max_length=150, blank=True)
    strasse = models.CharField("angefragte Straße", max_length=200, blank=True)
    plz = models.CharField("angefragte PLZ", max_length=10, blank=True)
    ort = models.CharField("angefragter Ort", max_length=100, blank=True)
    dienst = models.CharField("Dienst", max_length=4, choices=Dienst.choices)
    gueltig = models.BooleanField("gültig")
    status = models.CharField("Status des Dienstes", max_length=20)
    meldung = models.CharField("Meldung", max_length=200)
    referenz = models.CharField("Abfragenummer", max_length=100, blank=True)
    erg_name = models.CharField("Name", max_length=1, blank=True)
    erg_strasse = models.CharField("Straße", max_length=1, blank=True)
    erg_plz = models.CharField("PLZ", max_length=1, blank=True)
    erg_ort = models.CharField("Ort", max_length=1, blank=True)
    auskunft = models.TextField("Auskunft des Dienstes", blank=True)

    class Meta:
        verbose_name = "USt-ID-Prüfung"
        verbose_name_plural = "USt-ID-Prüfungen"
        ordering = ["-zeitpunkt", "-pk"]

    def save(self, *args, **kwargs):
        if self.pk:
            raise PermissionError("Der Nachweis einer USt-ID-Prüfung ist unveränderlich.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError("Der Nachweis einer USt-ID-Prüfung ist unveränderlich.")

    def __str__(self):
        return f"{self.ust_id} – {'gültig' if self.gueltig else 'nicht gültig'}"

    @property
    def abgleich(self) -> list:
        """Vergleich der angefragten Daten als Text, nur bei der qualifizierten Abfrage."""
        felder = (("Name", self.erg_name), ("Straße", self.erg_strasse), ("PLZ", self.erg_plz), ("Ort", self.erg_ort))
        return [f"{name}: {self.ABGLEICH.get(wert, wert)}" for name, wert in felder if wert and wert != "C"]

    @property
    def abweichung(self) -> bool:
        return "B" in (self.erg_name, self.erg_strasse, self.erg_plz, self.erg_ort)


class RadarGesehen(models.Model):
    """Preis-Radar „Gesehen“: blendet den Artikel im Mandanten aus, bis sich ek_kalk, ek_avg oder VK ändern (Stand beim Klick)."""

    artikel = models.ForeignKey(Artikel, on_delete=models.CASCADE, related_name="radar_gesehen")
    mandant = models.ForeignKey(Mandant, on_delete=models.CASCADE)
    ek_kalk = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    ek_avg = models.DecimalField(max_digits=12, decimal_places=4, null=True, blank=True)
    vk = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    gesehen_am = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Radar: gesehen"
        verbose_name_plural = "Radar: gesehen"
        constraints = [models.UniqueConstraint(fields=["artikel", "mandant"], name="radar_gesehen_eindeutig")]
