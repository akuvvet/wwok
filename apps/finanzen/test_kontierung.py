"""Belegliste für das Kontierungsbüro: je Mandant nach Rechnungsdatum (OKAY) oder nach Zahlung (ZONE)."""
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.einkauf.models import Lieferantenrechnung, RechnungStatus
from apps.kern.models import Mandant
from apps.stammdaten.models import Kunde, Lieferant
from apps.verkauf.models import Beleg, Belegart, Position

from . import kontierung
from .models import Zahlart
from .services import zahlung_buchen

APRIL, MAI = date(2026, 4, 20), date(2026, 5, 12)
VON, BIS = date(2026, 5, 1), date(2026, 5, 31)


@override_settings(SECURE_SSL_REDIRECT=False)
class KontierungTest(TestCase):
    def setUp(self):
        self.m = Mandant.objects.create(kurzname="ZONE", firmenname="ZONE Handel", belegexport_nach="zahlung")
        self.kunde = Kunde.objects.create(nummer="1", name1="Muster GmbH", ust_id="DE123456789")
        self.lf = Lieferant.objects.create(nummer="70001", name1="Großhandel AG")

    def rechnung(self, datum, preis="100", art=Belegart.RECHNUNG):
        b = Beleg.objects.create(mandant=self.m, art=art, kunde=self.kunde, belegdatum=datum)
        Position.objects.create(beleg=b, bezeichnung="Dienst", einzelpreis=Decimal(preis))
        b.abschliessen(**({"gutschrift_grund": "Kulanz"} if art == Belegart.GUTSCHRIFT else {}))
        Beleg.objects.filter(pk=b.pk).update(belegdatum=datum)
        b.refresh_from_db()
        return b

    def eingang(self, nummer, datum, brutto, bezahlt_am=None):
        return Lieferantenrechnung.objects.create(
            mandant=self.m, lieferant=self.lf, rechnungsnummer=nummer, datum=datum, faellig=datum, netto=Decimal(brutto),
            brutto=Decimal(brutto), bezahlt_am=bezahlt_am, bezahlter_betrag=Decimal(brutto) if bezahlt_am else None,
            status=RechnungStatus.BEZAHLT if bezahlt_am else RechnungStatus.OFFEN)

    def nummern(self, zeilen):
        return [z[3] for z in zeilen]

    def test_betrag_wie_in_den_musterdateien(self):
        self.assertEqual([kontierung.betrag_text(Decimal(w)) for w in ("254.07", "452.20", "5950.00", "-567.63")],
                         ["254.07", "452.2", "5950.0", "-567.63"])

    def test_nach_zahlung_nur_im_monat_vollstaendig_bezahlte(self):
        alt = self.rechnung(APRIL)       # im April erstellt, im Mai bezahlt: gehört in den Mai
        teil = self.rechnung(APRIL)      # im Mai nur angezahlt
        offen = self.rechnung(MAI)       # im Mai erstellt, unbezahlt
        frueh = self.rechnung(APRIL)     # schon im April bezahlt
        zahlung_buchen(alt, alt.summe_brutto, MAI, Zahlart.UEBERWEISUNG)
        zahlung_buchen(teil, Decimal("10"), MAI, Zahlart.UEBERWEISUNG)
        zahlung_buchen(frueh, frueh.summe_brutto, APRIL, Zahlart.UEBERWEISUNG)
        zeilen = kontierung.ausgang(self.m, VON, BIS)
        self.assertEqual(self.nummern(zeilen), [alt.nummer])
        self.assertEqual(zeilen[0], [kontierung.betrag_text(alt.summe_brutto), "", "3400", alt.nummer, "", "20.04.2026", "1000",
                                     "", "", "", "Muster GmbH", "DE123456789", "", ""])  # Datum bleibt das Rechnungsdatum
        self.assertNotIn(offen.nummer, self.nummern(zeilen))

    def test_nach_rechnungsdatum_alle_des_monats_gutschrift_negativ(self):
        Mandant.objects.filter(pk=self.m.pk).update(belegexport_nach="belegdatum")
        self.m.refresh_from_db()
        self.rechnung(APRIL)
        re = self.rechnung(MAI)
        gs = self.rechnung(MAI, "50", Belegart.GUTSCHRIFT)
        zeilen = kontierung.ausgang(self.m, VON, BIS)
        self.assertEqual(self.nummern(zeilen), [re.nummer, gs.nummer])
        self.assertEqual(zeilen[1][0], kontierung.betrag_text(-gs.summe_brutto))

    def test_eingang_je_einstellung(self):
        self.eingang("R-APR", APRIL, "254.07", bezahlt_am=MAI)
        self.eingang("R-MAI", MAI, "100")
        self.assertEqual(self.nummern(kontierung.eingang(self.m, VON, BIS)), ["R-APR"])
        self.m.belegexport_nach = "belegdatum"
        zeilen = kontierung.eingang(self.m, VON, BIS)
        self.assertEqual(self.nummern(zeilen), ["R-MAI"])
        self.assertEqual(zeilen[0][10], "Großhandel AG")

    def test_download_und_fremder_mandant(self):
        fremd = Mandant.objects.create(kurzname="OKAY", firmenname="OKAY Computer")
        Lieferantenrechnung.objects.create(mandant=fremd, lieferant=self.lf, rechnungsnummer="FREMD", datum=MAI, faellig=MAI,
                                           netto=Decimal("1"), brutto=Decimal("1"))
        self.eingang("R-APR", APRIL, "254.07", bezahlt_am=MAI)
        self.client.force_login(get_user_model().objects.create_user("t", password="x" * 14, is_staff=True))
        s = self.client.session
        s["mandant_id"] = self.m.pk
        s.save()
        seite = self.client.get(reverse("finanzen:datev"))
        self.assertContains(seite, "Belegliste für das Kontierungsbüro")
        self.assertContains(seite, "nach Zahlung")
        r = self.client.post(reverse("finanzen:datev_belegliste"), {"monat": "2026-05", "art": "eingang"})
        self.assertEqual(r["Content-Disposition"], 'attachment; filename="eingang-wwok-zone-2026-05.csv"')
        text = r.content.decode("utf-8").split("\r\n")
        self.assertEqual(text[0], ";".join(kontierung.SPALTEN))
        self.assertEqual(text[1], "254.07;;3400;R-APR;;20.04.2026;1000;;;;Großhandel AG;;;")
        self.assertNotIn("FREMD", r.content.decode("utf-8"))
        self.assertRedirects(self.client.post(reverse("finanzen:datev_belegliste"), {"monat": "", "art": "ausgang"}),
                             reverse("finanzen:datev"))
