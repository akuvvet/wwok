from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse


class VerwaltungKopfTest(TestCase):
    """Verwaltung: Kopf und Brotkrümel stehen fest, „Speichern“ rechts in den Brotkrümeln."""

    def setUp(self):
        self.admin = get_user_model().objects.create_superuser("admin", "a@a.de", "x" * 14)
        self.client.force_login(self.admin)

    def test_brotleiste_fest_mit_speichern_skript(self):
        html = self.client.get(reverse("admin:auth_user_change", args=[self.admin.pk])).content.decode()
        self.assertRegex(html, r'<div id="wwok-brotleiste">\s*<nav')
        self.assertIn("#container { height:100vh;", html)
        self.assertIn("knopf.textContent = 'Speichern'", html)
        self.assertIn('name="_save"', html)  # Ziel des Knopfs bleibt Djangos eigener Speichern-Knopf
        self.assertIn('WaWOK Warenwirtschaft', html)  # Kopf aus admin.site.site_header bleibt

    def test_anmeldung_ohne_brotleiste(self):
        self.client.logout()
        r = self.client.get(reverse("admin:login"))
        self.assertEqual(r.status_code, 200)
        self.assertNotContains(r, 'id="wwok-brotleiste"')

    def test_startseite_hat_feste_titelleiste_mit_menusuche(self):
        html = self.client.get(reverse("admin:index")).content.decode()
        self.assertRegex(html, r'<div id="wwok-titelleiste"><h1>Verwaltung</h1><span class="wwok-suchfeld"><input[^>]*id="wwok-menusuche"')
        self.assertRegex(html, r'<button type="button" id="wwok-menusuche-x"[^>]*hidden>×</button>')  # × leert die Suche
        self.assertNotIn("#wwok-titelleiste { position:sticky;", html)  # Titelleiste scrollt nicht
        self.assertIn("#content > #content-main { flex:1 1 auto; min-height:0; overflow:auto; }", html)  # nur Inhalt scrollt
        self.assertIn("html, body { height:100%; overflow:hidden; }", html)  # keine Seiten-Scrollleiste
        self.assertIn("#container > .main { flex:1 1 0; min-height:0; overflow:hidden; display:flex; align-items:stretch; }", html)  # überschreibt Djangos flex-shrink:0
        self.assertIn("align-self:stretch; height:100%;", html)  # Inhaltsspalte über die volle Höhe
        self.assertRegex(html, r"#wwok-titelleiste \{[^}]*grid-template-columns:1fr minmax\(0,360px\) 1fr;")  # Suchfeld in der Mitte, über den Reitern

    def test_knoepfe_ueber_der_liste_werden_nicht_abgeschnitten(self):
        # „Importieren“ / „… hinzufügen“ lagen mit Djangos margin-top:-48px oberhalb des scrollenden Bereichs – unsichtbar
        r = self.client.get(reverse("admin:stammdaten_artikel_changelist"))
        self.assertContains(r, "#content > #content-main > .object-tools { margin-top:0;")
        self.assertContains(r, 'class="object-tools"')
        self.assertContains(r, reverse("admin:stammdaten_artikel_import"))
        # und stehen rechts in der Suchleiste (#toolbar), Wunsch des Nutzers 27.11.2026
        self.assertContains(r, "werkzeug.classList.add('wwok-mit-knoepfen'); werkzeug.appendChild(knoepfe);")
        self.assertContains(r, "#toolbar.wwok-mit-knoepfen > .object-tools { float:none; margin:0 0 0 auto;")
        self.assertContains(r, 'id="toolbar"')

    def test_liste_ohne_suchfeld_bekommt_leiste_mit_knoepfen(self):
        # Liste ohne Suchfeld (Preislistenprofile): Knopf stand rechts neben dem Filterkasten; jetzt in einer Leiste
        # über der Liste wie bei Listen mit Suchfeld (RMA), Wunsch des Nutzers 20.12.2026
        r = self.client.get(reverse("admin:einkauf_preislistenprofil_changelist"))
        self.assertContains(r, reverse("admin:einkauf_preislistenprofil_add"))
        self.assertNotContains(r, 'id="toolbar"')  # Django liefert keine Leiste, das Skript legt sie an
        self.assertContains(r, "werkzeug.className = 'wwok-leiste-ohne-suche';")
        self.assertContains(r, "liste.insertBefore(werkzeug, liste.firstChild);")

    def test_startseite_neueste_aktionen_rechts_als_spalte(self):
        html = self.client.get(reverse("admin:index")).content.decode()
        self.assertIn('id="content" class="colMS"', html)
        self.assertIn("#content.colMS > #content-related { grid-column:2; grid-row:3;", html)
        self.assertIn("#content.colMS > #content-main { grid-column:1; grid-row:3;", html)
        # Raster muss die Flex-Regel schlagen (gleiche Spezifität), sonst rutscht „Neueste Aktionen“ unter den Inhalt
        self.assertIn("#container > .main > .content > #content.colMS { display:grid;", html)
        self.assertIn(".dashboard #content { width:auto; }", html)  # nicht auf Djangos 600px begrenzt

    def test_andere_seiten_ohne_menusuche(self):
        html = self.client.get(reverse("admin:auth_user_change", args=[self.admin.pk])).content.decode()
        self.assertNotIn('id="wwok-menusuche"', html)

    def test_laufende_nummern_scrollbar(self):
        """Nur #content-main scrollt; ohne diesen Bereich war die Seite abgeschnitten (01.12.2026, Stammnummern unten)."""
        html = self.client.get(reverse("admin:verkauf_nummernkreis_changelist")).content.decode()
        self.assertRegex(html, r'<div id="content-main">\s*<form method="post">')
        self.assertIn('name="stamm-K"', html)

    def test_eigene_verwaltungsseiten_haben_scrollbereich(self):
        from pathlib import Path
        from django.conf import settings
        fehlt = []
        for ordner in settings.TEMPLATES[0]["DIRS"]:
            for datei in Path(ordner, "admin").rglob("*.html"):
                text = datei.read_text(encoding="utf-8")
                if "{% block content %}" in text and "content-main" not in text:
                    fehlt.append(str(datei))
        self.assertEqual(fehlt, [])
