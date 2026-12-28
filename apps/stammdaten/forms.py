"""Formulare für die Bearbeitung von Kunden und Lieferanten im Dialog (Registerkarten statt Admin-Fieldsets)."""
from decimal import Decimal

from django import forms
from django.db import models
from django.forms import inlineformset_factory
from django.utils import formats, timezone

from .models import (Anrede, Ansprechpartner, Artikel, ArtikelMandant, Artikeltyp, EkHerkunft, Kategorie, Kunde, KundeMandant, Kundenanschrift,
                     Lieferant, LieferantMandant, PreisVorgabe, Steuerart, Steuersatz, SONDER_EK, _ek_quelle, _ek_quelle_ohne_sonder, ek_ohne_import, nummer_und_name,
                     guenstigster_ek_hinweis, sonder_ek_hinweis, vk_unter_ek, vk_unter_ek_text)

from .preise import stufenpreis

DATUM = forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})


def datum_felder(form):
    for feld in form.fields.values():
        if isinstance(feld, forms.DateField):
            feld.widget = forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})
        if isinstance(feld.widget, forms.Textarea):
            feld.widget.attrs["rows"] = 3


PARTNER_ADRESSE = ["name1", "name2", "name3", "strasse", "plz", "ort", "land", "telefon", "email", "email_weitere", "webseite",
                   "gesellschaftsform", "inhaber_gf"]
PARTNER_BANK = ["ust_id", "ust_id_geprueft_am", "kontoinhaber", "bank", "iban", "bic"]


def nummern_auswahl(form, *namen):
    """Stammtabellen mit Nummer (Anrede, Zahlungsbedingung, Versandart): Auswahl als „8 – Vorkasse“, sortiert nach Nummer,
    als Suchfeld (Nummer oder Text tippen). Inaktive Versandarten nur, wenn sie schon gewählt sind."""
    for name in namen:
        feld = form.fields.get(name)
        if feld is None:
            continue
        qs = feld.queryset.order_by("nummer")
        if hasattr(qs.model, "aktiv"):
            aktuell = getattr(form.instance, f"{name}_id", None)
            qs = qs.filter(models.Q(aktiv=True) | models.Q(pk=aktuell))
        feld.queryset = qs
        feld.label_from_instance = nummer_und_name
        feld.widget = SuchAuswahl(attrs=feld.widget.attrs, schluessel=name)
        feld.widget.choices, feld.widget.is_required = feld.choices, feld.required


KUNDE_TABS = [
    ("grund", "Grunddaten", ["nummer", "anrede"] + PARTNER_ADRESSE),
    ("einstufung", "Einstufung & Hinweis", ["kundenart", "preisstufe", "zahlungsbedingung", "standard_versandart", "gesperrt", "hinweis"]),
    ("bank", "Steuer & Bank", ["steuerart"] + PARTNER_BANK + ["lastschrift", "sepa_mandatsreferenz", "sepa_mandat_datum", "leitweg_id"]),
]


class KundeForm(forms.ModelForm):
    TABS = KUNDE_TABS  # Registerkarten: (Kennung, Titel, Felder)

    class Meta:
        model = Kunde
        fields = [f for _, _, felder in KUNDE_TABS for f in felder]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        datum_felder(self)
        nummern_auswahl(self, "anrede", "zahlungsbedingung", "standard_versandart")
        self.fields["land"].help_text = "Ländercode, z. B. DE"
        self.fields["email_weitere"].widget.attrs["rows"] = 2
        self.fields["steuerart"].required = False  # leer = Standard 1 (mit MwSt)

    def clean_steuerart(self):
        return self.cleaned_data.get("steuerart") or Steuerart.INLAND


class LieferantForm(forms.ModelForm):
    TABS = [
        ("grund", "Grunddaten", ["nummer", "kurzname", "anrede"] + PARTNER_ADRESSE),
        ("konditionen", "Konditionen & Hinweis", ["zahlungsbedingung", "standard_versandart", "mindestbestellwert", "versandkosten", "versandkostenfrei_ab",
                                                  "lieferzeit_tage", "gesperrt", "hinweis"]),
        ("bank", "Steuer & Bank", ["steuerart", "waehrung"] + PARTNER_BANK),
    ]

    class Meta:
        model = Lieferant
        fields = (["nummer", "kurzname", "anrede"] + PARTNER_ADRESSE
                  + ["zahlungsbedingung", "standard_versandart", "mindestbestellwert", "versandkosten", "versandkostenfrei_ab", "lieferzeit_tage", "gesperrt", "hinweis"]
                  + ["steuerart", "waehrung"] + PARTNER_BANK)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        datum_felder(self)
        nummern_auswahl(self, "anrede", "zahlungsbedingung", "standard_versandart")
        self.fields["land"].help_text = "Ländercode, z. B. DE"
        self.fields["email_weitere"].widget.attrs["rows"] = 2
        self.fields["steuerart"].required = False  # leer = Standard 1 (mit USt)
        self.fields["waehrung"].required = False  # leer = EUR

    def clean_steuerart(self):
        return self.cleaned_data.get("steuerart") or Steuerart.INLAND

    def clean_waehrung(self):
        return self.cleaned_data.get("waehrung") or "EUR"


class KundeMandantForm(forms.ModelForm):
    class Meta:
        model = KundeMandant
        fields = ["kreditlimit", "newsletter"]


class LieferantMandantForm(forms.ModelForm):
    class Meta:
        model = LieferantMandant
        fields = ["unsere_kundennummer"]


AP_FELDER = ["anrede", "vorname", "nachname", "abteilung", "email", "telefon", "durchwahl", "mobil", "hauptkontakt"]

class AnsprechpartnerForm(forms.ModelForm):
    """Ansprechpartner: Anrede aus der Tabelle als „2 – Herr“ (schmale Zeile, daher normale Auswahlliste)."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "anrede" in self.fields:
            self.fields["anrede"].queryset = Anrede.objects.order_by("nummer")
            self.fields["anrede"].label_from_instance = nummer_und_name


AnsprechpartnerKundeSet = inlineformset_factory(
    Kunde, Ansprechpartner, form=AnsprechpartnerForm, fk_name="kunde", fields=AP_FELDER + ["shop_zugang"], extra=3, can_delete=True)
AnsprechpartnerLieferantSet = inlineformset_factory(
    Lieferant, Ansprechpartner, form=AnsprechpartnerForm, fk_name="lieferant", fields=AP_FELDER, extra=3, can_delete=True)
AnschriftSet = inlineformset_factory(
    Kunde, Kundenanschrift, fields=["art", "standard", "name1", "name2", "strasse", "plz", "ort", "land"], extra=3, can_delete=True)

ARTIKEL_TABS = [
    ("grund", "Stammdaten", ["nummer", "typ", "bezeichnung", "bezeichnung_erweitert", "kategorie", "weitere_kategorien", "leistungskategorie", "hersteller",
                             "herstellernummer", "ean", "mengeneinheit", "steuersatz", "kostenstelle", "nicht_aktiv"]),
    # weitere Kennungen (Marktplätze, Bücher); die EAN steht bei den Stammdaten
    ("kennungen", "Kennungen", ["amazon_asin", "amazon_sku", "amazon_fnsku", "isbn", "upc", "ebay_id"]),
    # Reihenfolge = Raster mit drei Spalten: EK und Häkchen, dann VK1–VK3, dann Aufschlag VK1–VK3; danach UVP, EK3 und Sonder-EK, Preisgrenzen, Grundpreis
    ("preise", "Preise", ["kosten", "ek_manuell", "vk1_fuer_alle", "aufschlag_vk1_fuer_alle", "vk1", "vk2", "vk3",
                          "aufschlag_vk1", "aufschlag_vk2", "aufschlag_vk3",
                          "uvp", "sonder_ek",  # EK3 ausgeblendet (Entscheidung des Nutzers 17.12.2026: wurde nirgends gerechnet)
                          "sonder_ek_von", "sonder_ek_bis", "preiseinheit",
                          "vk_min", "vk_max", "grundpreis_faktor", "grundpreis_einheit"]),
    ("logistik", "Maße & Versand", ["laenge_cm", "breite_cm", "hoehe_cm", "gewicht_kg", "sperrgut", "zolltarifnummer",
                                    "garantie_monate", "eol_datum", "nachfolger", "esd_key", "download_link", "anleitung_link"]),
    ("online", "Online & Texte", ["online", "ohne_lieferantenupdate", "kurzbeschreibung", "keywords", "meta_titel", "meta_description", "meta_keywords"]),
    ("bilder", "Bilder", ["bild_mitsenden"]),  # die Galerie ergänzt masken.artikel_tabs
]


class SuchAuswahl(forms.Select):
    """Auswahlliste, die im Browser zum Suchfeld mit Sofortfilter wird (templates/_suchauswahl.html, Issue 58).
    suche: {Wert: zusätzlicher Suchtext, z. B. Nummer}; offline: Werte mit Marke „offline“."""

    def __init__(self, attrs=None, choices=(), schluessel="", suche=None, offline=(), marke="", aehnlich_feld="", tabelle=""):
        extra = {"data-suchauswahl": schluessel}
        if marke:  # Text der Marke für data-offline (Standard „offline“)
            extra["data-marke"] = marke
        if aehnlich_feld:  # ohne Suchbegriff oben Einträge mit ähnlicher Benennung wie dieses Feld des Formulars
            extra["data-aehnlich-feld"] = aehnlich_feld
        if tabelle:  # „*“ + Enter öffnet eine Tabelle mit Bestand und Preis (JSON von dieser Adresse)
            extra["data-tabelle"] = tabelle
        super().__init__({**(attrs or {}), **extra}, choices)
        self.suche, self.offline = suche or {}, set(offline)

    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex, attrs)
        wert = getattr(value, "value", value)
        if wert in self.suche:
            option["attrs"]["data-suche"] = self.suche[wert]
        if wert in self.offline:
            option["attrs"]["data-offline"] = "1"
        return option


class SuchAuswahlMehrfach(SuchAuswahl):
    """Mehrfachauswahl als Suchfeld: gewählte Einträge stehen als Kästchen mit × darüber (Wunsch des Nutzers 19.11.2026,
    weitere Kategorien des Artikels). Im Browser templates/_suchauswahl.html; ohne JavaScript bleibt die normale Mehrfachliste."""
    allow_multiple_selected = True
    value_from_datadict = forms.SelectMultiple.value_from_datadict
    value_omitted_from_data = forms.SelectMultiple.value_omitted_from_data


def kategorie_mit_nummer(feld, name="kategorie"):
    """Kategorie-Auswahl beschriften: Pfad mit Nummer in Klammern (Wunsch des Nutzers 07.12.2026), Pfad ohne Einzelabfragen."""
    from .models import Kategorie
    if hasattr(feld, "queryset"):
        feld.queryset = Kategorie.objects.select_related("eltern__eltern__eltern__eltern").order_by("name")
        feld.label_from_instance = lambda k: k.mit_nummer()


def kategorie_suchauswahl(form, name="kategorie"):
    """Kategoriefeld als Suchauswahl: Pfad und Nummer durchsuchbar und sichtbar, Offline-Kategorien markiert."""
    from .models import Kategorie
    feld = form.fields.get(name)
    if feld is None:
        return
    kategorie_mit_nummer(feld)
    huelle = feld.widget if hasattr(feld.widget, "widget") else None  # Verwaltung: Wrapper mit „+“/Bearbeiten-Symbolen bleibt
    alt = huelle.widget if huelle else feld.widget
    neu = SuchAuswahl(attrs=alt.attrs, schluessel="kategorie",
                      suche=dict(Kategorie.objects.exclude(nummer=None).values_list("pk", "nummer")),
                      offline=Kategorie.offline_ids())
    neu.choices, neu.is_required = feld.choices, alt.is_required
    if huelle:
        huelle.widget = neu
    else:
        feld.widget = neu


def leistungskategorie_suchauswahl(form):
    """Leistungskategorie (Typ L) wie die Artikelkategorie: Name mit Nummer in Klammern, als Suchfeld."""
    from .models import Leistungskategorie
    feld = form.fields.get("leistungskategorie")
    if feld is None or not hasattr(feld, "queryset"):
        return
    feld.queryset = Leistungskategorie.objects.order_by("name")
    feld.label_from_instance = lambda k: f"{k.name} ({k.nummer})" if k.nummer else k.name
    huelle = feld.widget if hasattr(feld.widget, "widget") else None
    alt = huelle.widget if huelle else feld.widget
    neu = SuchAuswahl(attrs=alt.attrs, schluessel="leistungskategorie")
    neu.choices, neu.is_required = feld.choices, alt.is_required
    if huelle:
        huelle.widget = neu
    else:
        feld.widget = neu


def nachfolger_suchauswahl(form):
    """Nachfolger als Suchfeld: Nummer, Bezeichnung, Herstellernummer und EAN durchsuchbar; ohne Suchbegriff stehen oben
    Artikel mit ähnlicher Bezeichnung. Der Artikel selbst kommt nicht in die Liste."""
    from .models import Artikel
    feld = form.fields.get("nachfolger")
    if feld is None:
        return
    if form.instance.pk:
        feld.queryset = feld.queryset.exclude(pk=form.instance.pk)
    feld.queryset = feld.queryset.order_by("nummer")
    huelle = feld.widget if hasattr(feld.widget, "widget") else None
    alt = huelle.widget if huelle else feld.widget
    suche = {pk: f"{hnr} {ean}".strip() for pk, hnr, ean in Artikel.objects.values_list("pk", "herstellernummer", "ean") if hnr or ean}
    from django.urls import reverse
    tabelle = reverse("stammdaten:artikel_tabelle") + (f"?ohne={form.instance.pk}" if form.instance.pk else "")
    neu = SuchAuswahl(attrs=alt.attrs, schluessel="nachfolger", suche=suche, marke="nicht aktiv", aehnlich_feld="bezeichnung", tabelle=tabelle,
                      offline=Artikel.objects.filter(nicht_aktiv=True).values_list("pk", flat=True))
    neu.choices, neu.is_required = feld.choices, alt.is_required
    if huelle:
        huelle.widget = neu
    else:
        feld.widget = neu


class EntwederOder(forms.CheckboxInput):
    """Häkchen, das wie ein Auswahlknopf aussieht: „VK1 für alle“ und „Aufschlag VK1 % für alle“ schließen sich aus
    (Wunsch des Nutzers 17.12.2026). Zweimal Klicken nimmt die Wahl wieder weg (_preiskopplung.html); gesendet wird wie
    beim Häkchen nur das gewählte Feld."""
    input_type = "radio"


class VkVorschlagForm(forms.ModelForm):
    """Leere VK zeigen den Vorschlag aus EK und Aufschlag. Bleibt er unverändert, wird nichts Festes gespeichert und der
    VK folgt weiter dem EK; erst ein selbst eingetippter Preis ist fest."""

    FIX = (("vk", "VK fixieren"), ("aufschlag", "Aufschlag fixieren"))

    vk1_fuer_alle = forms.BooleanField(label="VK1 für alle VKs übernehmen", required=False, widget=EntwederOder)
    aufschlag_vk1_fuer_alle = forms.BooleanField(label="Aufschlag VK1 % für alle übernehmen", required=False, widget=EntwederOder)
    # je Stufe: VK oder Aufschlag fix (als „fix“ neben den Feldern, Maske: _feld.html, Verwaltung: Skript in change_form.html)
    fix_vk1 = forms.ChoiceField(choices=FIX, required=False, widget=forms.HiddenInput)
    fix_vk2 = forms.ChoiceField(choices=FIX, required=False, widget=forms.HiddenInput)
    fix_vk3 = forms.ChoiceField(choices=FIX, required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        kategorie_suchauswahl(self)
        leistungskategorie_suchauswahl(self)
        nachfolger_suchauswahl(self)
        if "preiseinheit" in self.fields:  # leer = 1 (ältere Aufrufe, Verwaltung und Importe schicken das Feld nicht mit)
            self.fields["preiseinheit"].required = False
        if "ek_manuell" in self.fields:
            self.ek_feld_einrichten()
        # EK als Basis für die Live-Umrechnung VK ↔ Aufschlag in der Maske (wie stufenpreis: ohne Leistungskosten)
        ek, quelle = _ek_quelle(self.instance, mit_kosten=False) if self.instance.pk else (None, "")
        vorgabe = PreisVorgabe.objects.first()
        rund99 = "1" if vorgabe and vorgabe.rundung_99 else ""  # die Maske rundet live wie der Server (preise.runden)
        mindest = f"{vorgabe.mindest_rohertrag:f}" if vorgabe and vorgabe.mindest_rohertrag else ""  # wie preise.mit_mindest
        for stufe in (1, 2, 3):
            if f"vk{stufe}" in self.fields:
                self.fields[f"vk{stufe}"].widget.attrs.update({"data-ek": "" if ek is None else str(ek), "data-ek-quelle": quelle,
                                                               "data-rund99": rund99, "data-mindest": mindest})
        if self.instance.typ == Artikeltyp.A and "sonder_ek" in self.fields:
            # Sonder-EK live (Wunsch des Nutzers 17.12.2026): die Maske prüft Gültigkeit und Vorrang wie sonder_ek_gilt/_mit_sonder_ek
            # und braucht dafür den EK ohne Sonder-EK, den Bestand (Sonder-EK ohne Enddatum) und das heutige Datum
            basis, basis_quelle = _ek_quelle_ohne_sonder(self.instance) if self.instance.pk else (None, "")
            for stufe in (1, 2, 3):
                if f"vk{stufe}" in self.fields:
                    self.fields[f"vk{stufe}"].widget.attrs.update({"data-ek-basis": "" if basis is None else str(basis),
                                                                   "data-ek-quelle-basis": basis_quelle})
            bestand = Decimal("0")
            if self.instance.pk:
                from apps.lager.models import Lagerbewegung
                bestand = Lagerbewegung.objects.filter(artikel_id=self.instance.pk).aggregate(s=models.Sum("menge"))["s"] or Decimal("0")
            self.fields["sonder_ek"].widget.attrs.update({"data-heute": timezone.localdate().isoformat(), "data-bestand": str(bestand)})
        if self.instance.pk and self.instance.typ != Artikeltyp.L:
            for stufe in (1, 2, 3):
                feld, preis = f"vk{stufe}", stufenpreis(self.instance, stufe)
                if feld in self.fields and getattr(self.instance, feld) is None and preis is not None:
                    self.initial[feld] = preis
                    self.fields[feld].show_hidden_initial = True  # beim Speichern zählt, was angezeigt war, nicht der aktuelle Vorschlag
                    self.fields[feld].widget.attrs["data-vorschlag"] = str(preis)
                    self.fields[feld].help_text = "Vorschlag aus EK und Aufschlag, folgt dem EK. Ein eingetippter VK wird fix."
        self.fix_einrichten()
        if self.instance.pk and not self.is_bound:  # fester VK unter dem gültigen EK: rot (Wunsch des Nutzers 10.12.2026)
            stufen = vk_unter_ek(self.instance, ek)
            for stufe in stufen:
                feld = self.fields.get(f"vk{stufe}")
                if feld is not None:
                    feld.help_text = vk_unter_ek_text(self.instance, ek, [stufe])
                    feld.ek_rot = True
                    feld.widget.attrs["class"] = (feld.widget.attrs.get("class", "") + " gefahr-text").strip()

    def fix_einrichten(self):
        """Je Stufe entweder VK oder Aufschlag fixieren: fester VK wird gespeichert, sonst folgt der VK dem EK + Aufschlag.
        Ohne Auswahl (z. B. ältere Aufrufe) gilt die bisherige Vorschlag-Regel."""
        for stufe in (1, 2, 3):
            vk, auf, name = f"vk{stufe}", f"aufschlag_vk{stufe}", f"fix_vk{stufe}"
            if vk not in self.fields or auf not in self.fields:
                continue
            if self.is_bound:
                gewaehlt = self.data.get(name, "")
            elif self.instance.pk:
                gewaehlt = "vk" if getattr(self.instance, vk) is not None else "aufschlag"
            elif getattr(self.instance, vk) is not None or getattr(self.instance, auf) is not None:
                gewaehlt = "vk" if getattr(self.instance, vk) is not None else "aufschlag"  # Kopie einer Vorlage
            else:
                gewaehlt = ""  # neuer Artikel: die Maske wählt beim ersten Tippen
            self.fields[vk].fix = (name, "vk", gewaehlt == "vk")
            self.fields[auf].fix = (name, "aufschlag", gewaehlt == "aufschlag")
            self.fields[vk].widget.attrs["data-fix"] = gewaehlt  # Verwaltung baut daraus die „fix“-Auswahl

    def ek_feld_einrichten(self):
        """EK-Preis netto mit Komma; gilt, solange kein Import-EK vorliegt (der Wareneingang ändert den EK nicht)."""
        feld = self.fields["ek_manuell"]
        feld.localize, feld.widget = True, forms.TextInput(attrs={"inputmode": "decimal", "autocomplete": "off"})
        feld.widget.is_localized = True
        feld.error_messages["invalid"] = "Bitte einen Betrag wie 12,50 eingeben."
        a = self.instance
        if not a.pk:
            return
        ek, quelle = _ek_quelle(a, mit_kosten=False)
        if ek is None:
            feld.help_text = "EK fehlt – bitte EK-Preis eintragen."
        else:
            text = f"Aktueller EK: {formats.number_format(ek, 2, use_l10n=True)} € ({quelle})"
            datum = a.ek_datum(quelle)
            if datum:
                text += f" vom {formats.date_format(timezone.localtime(datum), 'd.m.Y')}"
            if quelle == "Wareneingang":
                text += " – alter EK aus einem Wareneingang; ein eingetragener EK-Preis ersetzt ihn."
            elif quelle == SONDER_EK:
                text += " – günstigerer Fremdeinkauf, hat Vorrang vor dem Preislisten-EK."
            elif quelle != "manuell":
                text += " – der Import-EK ist maßgebend und hat Vorrang vor dem manuellen EK."
            if quelle not in ("manuell", "Wareneingang"):
                # Import- bzw. Sonder-EK gilt: das Feld zeigt diesen EK gesperrt statt eines alten, nicht mehr gültigen
                # Handwerts (Wunsch des Nutzers 10.12.2026); der gespeicherte manuelle EK bleibt unverändert (clean_ek_manuell)
                feld.disabled = True
                self.initial["ek_manuell"] = ek.quantize(Decimal("0.01"))
                feld.widget.attrs["title"] = "Gültiger EK – ändert sich über Preisliste bzw. Sonder-EK"
                if a.ek_manuell is not None and a.ek_manuell != ek:
                    text += f" Eingetragener EK {formats.number_format(a.ek_manuell, 2, use_l10n=True)} € zählt nicht."
            sonder = sonder_ek_hinweis(a)
            if sonder:
                text += f" {sonder}"
            herkunft = guenstigster_ek_hinweis(a)  # wo der günstigste EK herkommt (Wunsch des Nutzers 10.12.2026)
            if herkunft:
                text += f" {herkunft}"
            feld.help_text = text
            rot = ek_ohne_import(a, quelle)
            if rot:  # rot in der Maske (Wunsch des Nutzers 02.12.2026)
                feld.help_text = f"{text} {rot}"
                feld.ek_rot = True
                feld.widget.attrs["class"] = (feld.widget.attrs.get("class", "") + " gefahr-text").strip()

    def clean_preiseinheit(self):
        wert = self.cleaned_data.get("preiseinheit")
        return 1 if wert is None else wert  # 0 bleibt stehen und wird vom Modell abgelehnt

    def clean_ek_manuell(self):
        if self.fields["ek_manuell"].disabled:  # Feld zeigt nur den gültigen EK an: gespeicherter Wert bleibt
            return self.instance.ek_manuell
        ek = self.cleaned_data.get("ek_manuell")
        if ek is not None and ek < 0:
            raise forms.ValidationError("Der EK-Preis darf nicht negativ sein.")
        return ek

    def save(self, commit=True):
        # Herkunft „manuell“ nur, wenn der manuelle EK auch gilt; ein übernommener EK (Import) behält seine Herkunft
        a = self.instance
        if ("ek_manuell" in self.changed_data or (not a.pk and a.ek_manuell is not None)) and a.typ == Artikeltyp.A:  # neu, auch als Kopie
            if a.ek_herkunft == EkHerkunft.WARENEINGANG and a.ek_manuell is not None:
                a.durchschnitts_ek = None  # alter Wareneingangs-EK zählt nicht mehr, der eingetragene EK ersetzt ihn
            if not a.durchschnitts_ek:
                a.ek_herkunft_setzen(EkHerkunft.MANUELL)
        return super().save(commit)

    def aufschlag_fuer_vorschlag(self, daten, stufe):
        """Eingetragener Aufschlag der Stufe, sonst der geerbte aus Kategorie bzw. globaler Vorgabe (wie preise.aufschlag)."""
        from .preise import aufschlag
        eigener = daten.get(f"aufschlag_vk{stufe}")
        if eigener is not None:
            return eigener
        return aufschlag(Artikel(kategorie=daten.get("kategorie", self.instance.kategorie if self.instance.kategorie_id else None)), stufe)

    def ek_fuer_vorschlag(self, daten):
        """EK, mit dem der VK aus dem Aufschlag entsteht: wie in der Maske der eingetippte manuelle EK, solange er gilt."""
        server, quelle = _ek_quelle(self.instance, mit_kosten=False) if self.instance.pk else (None, "")
        if "ek_manuell" in self.fields and (quelle == "manuell" or server is None):
            return daten.get("ek_manuell")
        if "ek_manuell" in self.fields and quelle == "Wareneingang" and daten.get("ek_manuell") is not None:
            return daten["ek_manuell"]  # eingetippter EK ersetzt den alten Wareneingangs-EK
        return server

    def clean(self):
        daten = super().clean()
        if daten.get("aufschlag_vk1_fuer_alle") and daten.get("vk1_fuer_alle"):  # entweder oder (Wunsch des Nutzers 17.12.2026)
            self.add_error("aufschlag_vk1_fuer_alle", "Bitte nur eines wählen: VK1 für alle oder Aufschlag VK1 % für alle.")
            return daten
        if daten.get("aufschlag_vk1_fuer_alle") and "aufschlag_vk2" in self.fields and "aufschlag_vk1" not in self.errors:
            if daten.get("aufschlag_vk1") is None:
                self.add_error("aufschlag_vk1_fuer_alle", "Bitte zuerst Aufschlag VK1 eintragen.")
            else:
                daten["aufschlag_vk2"] = daten["aufschlag_vk3"] = daten["aufschlag_vk1"]
                # alle Stufen folgen dem EK + Aufschlag, auch VK1 (Wunsch des Nutzers 17.12.2026: ein fixer VK1 blieb sonst stehen)
                for stufe in (1, 2, 3):
                    daten[f"fix_vk{stufe}"] = "aufschlag"
        if daten.get("vk1_fuer_alle") and "vk1" not in self.errors:  # VK1 fest für alle Stufen: die Fix-Auswahl spielt dann keine Rolle
            if daten.get("vk1") is None:
                self.add_error("vk1_fuer_alle", "Bitte zuerst VK1 eintragen.")
            else:
                daten["vk2"] = daten["vk3"] = daten["vk1"]
            return daten
        leistung = daten.get("typ", self.instance.typ) == Artikeltyp.L  # Leistungen haben keinen Aufschlag, der VK ist immer fest
        for stufe in (1, 2, 3):
            feld, fix = f"vk{stufe}", None if leistung else daten.get(f"fix_vk{stufe}")
            if fix == "aufschlag":  # VK folgt dem EK + Aufschlag, nichts Festes speichern – aber nur, wenn das einen Preis ergibt
                if self.ek_fuer_vorschlag(daten) is None or self.aufschlag_fuer_vorschlag(daten, stufe) is None:
                    # nur melden, wenn sonst ein eingetragener VK verloren ginge; ein leerer VK bleibt einfach leer
                    if daten.get(feld) is not None and f"aufschlag_vk{stufe}" not in self.errors:
                        self.add_error(f"aufschlag_vk{stufe}", f"Ohne EK und Aufschlag ergibt sich kein VK{stufe} – bitte den VK fixieren.")
                else:
                    daten[feld] = None
            elif fix == "vk" and feld in self.fields and daten.get(feld) is None and feld not in self.errors:
                self.add_error(feld, f"Bitte VK{stufe} eintragen oder den Aufschlag fixieren.")
            elif not fix and self.instance.pk and feld in self.fields and getattr(self.instance, feld) is None:  # bisherige Regel
                try:
                    if daten.get(feld) == self.fields[feld].to_python(self.data.get(self.add_initial_prefix(feld))):
                        daten[feld] = None
                except forms.ValidationError:
                    pass
        return daten


class ArtikelForm(VkVorschlagForm):
    TABS = ARTIKEL_TABS

    class Meta:
        model = Artikel
        fields = [f for _, _, felder in ARTIKEL_TABS for f in felder]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        datum_felder(self)
        if "weitere_kategorien" in self.fields:  # Suchfeld mit Kästchen je gewählter Kategorie; die Hauptkategorie bleibt das Feld darüber
            feld = self.fields["weitere_kategorien"]
            kategorie_mit_nummer(feld)
            feld.widget = SuchAuswahlMehrfach(attrs={"size": 5}, schluessel="kategorie",
                                              suche=dict(Kategorie.objects.exclude(nummer=None).values_list("pk", "nummer")),
                                              offline=Kategorie.offline_ids())
            feld.widget.choices = feld.choices
        if not self.instance.pk and not self.is_bound and not self.instance.steuersatz_id:
            # neuer Artikel: Standardsatz ID 1 = 19 % vorbelegen (Entscheidungen 19.11. und 26.11.2026); eine Kopie bringt ihren eigenen mit
            standard = Steuersatz.standard()
            if standard and (standard.nummer == 1 or standard.prozent == Decimal("19")) and "steuersatz" in self.fields:
                self.initial.setdefault("steuersatz", standard.pk)
        # P-Artikel sind eine eigene Tabelle (Preislisten); hier nur A, L und G
        self.fields["typ"].choices = [(w, n) for w, n in Artikeltyp.choices if w != Artikeltyp.P]
        if self.instance.pk:  # Typwechsel würde Bestand und Belege verfälschen
            self.fields["typ"].disabled = True

    def clean(self):
        daten = super().clean()
        if daten.get("esd_key"):  # ESD-Keys nur für Typ A der Kategorie Software (wie in der ESD-Verwaltung)
            from apps.esd.views import software_kategorien
            ids = software_kategorien()
            kat = daten.get("kategorie")
            if daten.get("typ", self.instance.typ) != Artikeltyp.A or (ids is not None and (kat is None or kat.pk not in ids)):
                self.add_error("esd_key", "ESD-Keys gibt es nur für Lagerartikel (A) der Kategorie Software.")
        return daten


class ArtikelMandantForm(forms.ModelForm):
    class Meta:
        model = ArtikelMandant
        fields = ["lagerplatz", "mindestbestand", "maximalbestand"]

    def clean(self):
        daten = super().clean()
        mi, ma = daten.get("mindestbestand"), daten.get("maximalbestand")
        if mi is not None and ma is not None and ma < mi:
            self.add_error("maximalbestand", "Der Maximalbestand darf nicht unter dem Mindestbestand liegen.")
        return daten


class KategorieForm(forms.ModelForm):
    """Kategorie in der Verwaltung (Wunsch des Nutzers 07.12.2026): Oberkategorie als Suchfeld mit Nummer in Klammern;
    die Nummer wird beim Wählen der Oberkategorie nach dem Schema vorgeschlagen (Kategorie.nummer_vorschlaege)."""

    class Meta:
        from .models import Kategorie as _K
        model = _K
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from .models import Kategorie
        if "nummer" in self.fields:
            self.fields["nummer"].help_text = ("Schema: Nummer der Oberkategorie + fortlaufende Endung, z. B. 103 → 103101, 103102 … "
                                               "Beim Wählen der Oberkategorie wird die nächste freie Nummer vorgeschlagen.")
        feld = self.fields.get("eltern")
        if feld is None:
            return
        kategorie_mit_nummer(feld)
        if self.instance.pk:  # sich selbst und die eigenen Unterkategorien nicht als Oberkategorie anbieten
            feld.queryset = feld.queryset.exclude(pk__in=self.instance.mit_unterkategorien())
        huelle = feld.widget if hasattr(feld.widget, "widget") else None
        alt = huelle.widget if huelle else feld.widget
        neu = SuchAuswahl(attrs={**alt.attrs, "data-nummer-vorschlag": "1"}, schluessel="kategorie",
                          suche=dict(Kategorie.objects.exclude(nummer=None).values_list("pk", "nummer")),
                          offline=Kategorie.offline_ids())
        neu.choices, neu.is_required = feld.choices, False
        if huelle:
            huelle.widget = neu
        else:
            feld.widget = neu
