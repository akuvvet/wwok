"""Regel des Nutzers 02.12.2026: Artikelnummern von A-, G- und L-Artikeln sind auch untereinander nie doppelt –
ohne Unterschied von Groß- und Kleinschreibung und ohne Leerzeichen am Rand."""
from decimal import Decimal as D

from django.core.exceptions import ValidationError
from django.test import TestCase

from .models import Artikel, Artikeltyp, Stammnummer, Steuersatz


class ArtikelnummerEindeutigTest(TestCase):
    def setUp(self):
        self.st = Steuersatz.objects.create(bezeichnung="19", prozent=D("19"))
        self.a = Artikel.objects.create(nummer="ABC-1", bezeichnung="Maus", typ=Artikeltyp.A, steuersatz=self.st)

    def neu(self, nummer, typ):
        return Artikel(nummer=nummer, bezeichnung="Neu", typ=typ, steuersatz=self.st)

    def test_gleiche_nummer_ueber_alle_typen_verboten(self):
        for typ in (Artikeltyp.A, Artikeltyp.G, Artikeltyp.L):
            with self.subTest(typ=typ), self.assertRaisesMessage(ValueError, "ABC-1 ist ein"):
                self.neu("ABC-1", typ).save()
        self.assertEqual(Artikel.objects.count(), 1)

    def test_gross_klein_und_leerzeichen_zaehlen_als_gleich(self):
        for nummer in ("abc-1", " ABC-1 ", "Abc-1\t"):
            with self.subTest(nummer=nummer), self.assertRaisesMessage(ValueError, "schon vergeben"):
                self.neu(nummer, Artikeltyp.L).save()

    def test_meldung_nennt_den_typ_des_vorhandenen(self):
        g = Artikel.objects.create(nummer="G-7", bezeichnung="PC", typ=Artikeltyp.G, steuersatz=self.st)
        with self.assertRaisesMessage(ValueError, f"G-7 ist ein {g.get_typ_display()}-Artikel"):
            self.neu("g-7", Artikeltyp.A).save()

    def test_formularpruefung_am_feld_nummer(self):
        with self.assertRaises(ValidationError) as fehler:
            self.neu("abc-1", Artikeltyp.G).full_clean()
        self.assertIn("nummer", fehler.exception.message_dict)
        self.assertIn("nie doppelt", fehler.exception.message_dict["nummer"][0])

    def test_eigener_artikel_darf_weiter_speichern_und_umbenennen(self):
        self.a.bezeichnung = "Maus neu"
        self.a.save()
        self.a.nummer = "abc-1"  # nur die Schreibweise der eigenen Nummer
        self.a.save()
        self.a.nummer = "ABC-2 "
        self.a.save()
        self.a.refresh_from_db()
        self.assertEqual(self.a.nummer, "ABC-2")

    def test_umbenennen_auf_fremde_nummer_verboten(self):
        l = Artikel.objects.create(nummer="L-1", bezeichnung="Arbeit", typ=Artikeltyp.L, steuersatz=self.st)
        l.nummer = "abc-1"
        with self.assertRaisesMessage(ValueError, "schon vergeben"):
            l.save()

    def test_leere_nummer_verboten(self):
        with self.assertRaisesMessage(ValueError, "Artikelnummer fehlt"):
            self.neu("  ", Artikeltyp.A).save()

    def test_nummernvorschlag_ueberspringt_alle_typen(self):
        Artikel.objects.create(nummer="5000", bezeichnung="Leistung", typ=Artikeltyp.L, steuersatz=self.st)
        Stammnummer.setzen(Stammnummer.Art.ARTIKEL, 5000)
        self.assertEqual(Stammnummer.vorschlag(Stammnummer.Art.ARTIKEL), "5001")
        Stammnummer.setzen(Stammnummer.Art.GRUPPE, 5000)
        self.assertEqual(Stammnummer.vorschlag(Stammnummer.Art.GRUPPE), "5001")


class ArtikelmaskeNummerTest(TestCase):
    def test_maske_meldet_doppelte_nummer_am_feld(self):
        from django.contrib.auth import get_user_model
        from django.urls import reverse

        from apps.kern.models import Mandant
        st = Steuersatz.objects.get(nummer=1)
        Artikel.objects.create(nummer="LEIST-1", bezeichnung="Arbeitszeit", typ=Artikeltyp.L, steuersatz=st)
        m = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        self.client.force_login(get_user_model().objects.create_superuser("chef", password="x" * 14))
        s = self.client.session
        s["mandant_id"] = m.pk
        s.save()
        daten = {"nummer": "leist-1 ", "typ": "A", "bezeichnung": "Maus", "steuersatz": st.pk, "mengeneinheit": "Stück",
                 "md-mindestbestand": "", "md-maximalbestand": "", "md-lagerplatz": ""}
        r = self.client.post(reverse("stammdaten:artikel_neu"), daten)
        self.assertEqual(r.status_code, 422)
        self.assertContains(r, "ist schon vergeben", status_code=422)
        self.assertFalse(Artikel.objects.filter(bezeichnung="Maus").exists())
