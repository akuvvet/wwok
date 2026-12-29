from django import forms
from django.contrib import admin
from django.urls import reverse
from django.utils.html import format_html

from .models import KatalogArtikel, KatalogRegel, KatalogSeo, Produktdaten, Shop, ShopBestellung, SyncProtokoll


class KatalogRegelForm(forms.ModelForm):
    """Lieferant und Kategorie im Shop als Suchfeld (Wunsch des Nutzers 05.12.2026), wie die Kategorie in der Artikelmaske."""

    class Meta:
        model = KatalogRegel
        fields = "__all__"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        from apps.stammdaten.forms import SuchAuswahl, kategorie_suchauswahl
        from apps.stammdaten.models import Lieferant
        kategorie_suchauswahl(self)
        feld = self.fields.get("lieferant")
        if feld is not None:
            huelle = feld.widget if hasattr(feld.widget, "widget") else None  # „+“/Bearbeiten-Symbole der Verwaltung bleiben
            alt = huelle.widget if huelle else feld.widget
            neu = SuchAuswahl(attrs=alt.attrs, schluessel="lieferant",
                              suche={pk: kurz for pk, kurz in Lieferant.objects.exclude(kurzname="").values_list("pk", "kurzname")})
            neu.choices, neu.is_required = alt.choices, alt.is_required
            if huelle:
                huelle.widget = neu
            else:
                feld.widget = neu


class KatalogRegelInline(admin.StackedInline):
    model = KatalogRegel
    form = KatalogRegelForm
    extra = 0
    fields = [("name", "aktiv"), "lieferant", "lieferanten_kategorien", "hersteller", "einschluss", "ausschluss", ("mindestbestand", "ek_min", "ek_max"),
              ("aufschlag", "mindest_rohertrag"), "kategorie", "lieferzeit_id", "nur_mit_bild"]


@admin.register(Shop)
class ShopAdmin(admin.ModelAdmin):
    list_display = ["name", "mandant", "url", "aktiv", "letzter_bestellimport", "letzter_abgleich"]
    list_filter = ["mandant", "aktiv"]
    readonly_fields = ["geheimnis", "senden"]
    inlines = [KatalogRegelInline]
    fieldsets = [
        ("Shop", {"fields": ["name", "mandant", "url", "aktiv"]}),
        ("Zugang", {"fields": ["client_id", "geheimnis"]}),
        ("Abgleich", {"fields": ["bestand_puffer", "preisstufe", "preisstufe_kunden", "regel_kunden_id", "artikeldaten_takt", "verkaufskanal_id", "senden"]}),
        ("Bestellungen", {"fields": ["standard_zahlungsbedingung", "zahlungszuordnung"]}),
        ("Bitte um Bewertung", {"fields": ["bewertung_link", "bewertung_tage"]}),
        ("Katalogartikel aus Preislisten", {"fields": ["katalog_takt"]}),
        ("Filtermerkmale im Shop", {"fields": ["filter_kategorien"]}),
    ]
    filter_horizontal = ["filter_kategorien"]

    @admin.display(description="Secret Access Key")
    def geheimnis(self, obj):
        return f"steht nicht hier, sondern in der .env als {obj.secret_variable}" if obj.pk else "steht nach dem ersten Sichern hier"

    @admin.display(description="Jetzt senden")
    def senden(self, obj):
        return format_html('<a href="{}">Zur Shop-Seite: Bestand, Preise und Artikeldaten senden</a>', reverse("shop:uebersicht"))


class NurLesen(admin.ModelAdmin):
    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False  # sonst würde ein erneuter Import die Bestellung doppelt anlegen


@admin.register(ShopBestellung)
class ShopBestellungAdmin(NurLesen):
    list_display = ["importiert_am", "shop", "bestellnummer", "beleg", "zahlung_gebucht", "zahlung_gemeldet", "versand_gemeldet_am", "bewertung_mail_am", "hinweis"]
    list_filter = ["shop"]


@admin.register(SyncProtokoll)
class SyncProtokollAdmin(NurLesen):
    list_display = ["zeitpunkt", "shop", "art", "erfolgreich", "meldung"]
    list_filter = ["shop", "art", "erfolgreich"]


@admin.register(KatalogArtikel)
class KatalogArtikelAdmin(NurLesen):
    list_display = ["nummer", "shop", "regel", "preislistenartikel", "gemeldeter_bestand", "gemeldeter_preis", "im_shop_aktiv", "gesendet_am"]
    list_filter = ["shop", "im_shop_aktiv", "regel"]
    search_fields = ["nummer"]
    change_list_template = "admin/shop/katalogartikel/change_list.html"  # Knöpfe „Excel-Export“ und „SEO-Import“

    def get_urls(self):
        from django.urls import path
        return [path("excel-export/", self.admin_site.admin_view(self.excel_export), name="shop_katalogartikel_export"),
                path("seo-import/", self.admin_site.admin_view(self.seo_import), name="shop_katalogartikel_seo_import"),
                ] + super().get_urls()

    def changelist_view(self, request, extra_context=None):
        return super().changelist_view(request, {**(extra_context or {}), "shops": Shop.objects.order_by("name"),
                                                 "darf_seo": request.user.has_perm("shop.change_katalogseo")})

    @staticmethod
    def _shop(request):
        """Gewählter Shop (?shop=…); gibt es nur einen, ist er es."""
        from django.shortcuts import get_object_or_404
        wert = request.POST.get("shop") or request.GET.get("shop")
        if wert:
            return get_object_or_404(Shop, pk=wert) if str(wert).isdigit() else None
        shops = list(Shop.objects.all()[:2])
        return shops[0] if len(shops) == 1 else None

    def excel_export(self, request):
        """Alle im Shop aktiven Katalogartikel als Excel zum Ausfüllen der SEO-Texte (Wunsch des Nutzers 19.12.2026)."""
        from django.core.exceptions import PermissionDenied
        from django.http import HttpResponse
        from django.utils import timezone
        from django.utils.text import slugify

        from . import katalog_seo
        if not self.has_view_permission(request):
            raise PermissionDenied
        shop = self._shop(request)
        if shop is None:
            from django.contrib import messages
            from django.shortcuts import redirect
            messages.error(request, "Bitte zuerst einen Shop wählen.")
            return redirect("admin:shop_katalogartikel_changelist")
        antwort = HttpResponse(katalog_seo.exportieren(shop),
                               content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
        name = f"Katalogartikel-SEO-{slugify(shop.name) or shop.pk}-{timezone.localdate():%Y-%m-%d}.xlsx"
        antwort["Content-Disposition"] = f'attachment; filename="{name}"'
        return antwort

    def seo_import(self, request):
        """SEO-Texte für Katalogartikel mit Vorschau übernehmen (Wunsch des Nutzers 19.12.2026), siehe katalog_seo.py."""
        import base64
        import binascii

        from django.contrib import messages
        from django.core.exceptions import PermissionDenied
        from django.shortcuts import redirect
        from django.template.response import TemplateResponse

        from apps.stammdaten.leistung_import import ImportFehler

        from . import katalog_seo
        if not request.user.has_perm("shop.change_katalogseo"):
            raise PermissionDenied
        liste_url = reverse("admin:shop_katalogartikel_changelist")
        shop = self._shop(request)
        fehler, plan, daten, name = [], None, "", ""
        if request.method == "POST":
            inhalt = b""
            if shop is None:
                fehler = ["Bitte einen Shop wählen."]
            elif "bestaetigen" in request.POST:
                name = request.POST.get("dateiname", "")
                try:
                    inhalt = base64.b64decode(request.POST.get("daten", ""), validate=True)
                except (binascii.Error, ValueError):
                    inhalt = b""
            else:
                datei = request.FILES.get("datei")
                if datei is None or datei.size > 8 * 1024 * 1024:
                    fehler = ["Bitte eine CSV- oder Excel-Datei bis 8 MB auswählen."]
                else:
                    name, inhalt = datei.name, datei.read()
            if inhalt:
                try:
                    plan = katalog_seo.planen(shop, name, inhalt)
                except ImportFehler as e:
                    fehler, plan = [str(e)] + e.fehler[:30], None
            elif not fehler:
                fehler = ["Die Datei konnte nicht gelesen werden. Bitte erneut hochladen."]
            if plan is not None and "bestaetigen" in request.POST:
                anzahl = katalog_seo.ausfuehren(shop, plan)
                messages.success(request, f"SEO-Import ({shop.name}): {anzahl} Katalogartikel geändert, {plan['unveraendert']} unverändert"
                                          + (f", {len(plan['fehler'])} Zeile(n) übersprungen" if plan["fehler"] else "")
                                          + ". Der nächste Katalogabgleich schickt die Texte an den Shop.")
                return redirect(liste_url)
            if plan is not None:
                daten = base64.b64encode(inhalt).decode()
        return TemplateResponse(request, "admin/shop/katalog_seo_import.html", {
            **self.admin_site.each_context(request), "title": "SEO-Texte für Katalogartikel importieren", "opts": self.opts,
            "fehler": fehler, "plan": plan, "daten": daten, "dateiname": name, "liste_url": liste_url, "shop": shop,
            "shops": Shop.objects.order_by("name")})


@admin.register(KatalogSeo)
class KatalogSeoAdmin(admin.ModelAdmin):
    list_display = ["nummer", "shop", "meta_titel", "geaendert_am", "gesendet_am"]
    list_filter = ["shop"]
    search_fields = ["nummer", "meta_titel"]
    readonly_fields = ["geaendert_am", "gesendet_am"]

    def save_model(self, request, obj, form, change):
        from django.utils import timezone
        if form.changed_data:
            obj.geaendert_am = timezone.now()  # geht beim nächsten Katalogabgleich hinaus
        super().save_model(request, obj, form, change)


@admin.register(Produktdaten)
class ProduktdatenAdmin(admin.ModelAdmin):
    """Löschen erlaubt: Der nächste Katalogabgleich fragt Icecat dann erneut."""
    list_display = ["schluessel", "gefunden", "titel", "abgerufen_am", "meldung"]
    list_filter = ["gefunden"]
    search_fields = ["schluessel", "titel"]
    readonly_fields = ["schluessel", "gefunden", "titel", "beschreibung", "bilder", "meldung", "abgerufen_am"]

    def has_add_permission(self, request):
        return False
