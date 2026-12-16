"""Legt die 40 PC-Systeme aus der API-Preisliste an (apps/stammdaten/pc_systeme_api.py, Auftrag des Nutzers 15.12.2026).

    python manage.py pc_systeme_anlegen --probe   # nur zeigen, nichts speichern
    python manage.py pc_systeme_anlegen           # anlegen und zusammenstellen

Vorhandene Vorlagen (gleicher Name) bekommen nur das aktuelle Bezeichnungsmuster (Teile, Nummer und Preis bleiben). „im Shop anbieten“ bleibt aus; der Systemartikel ist offline.
"""
from decimal import Decimal

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.stammdaten import systeme
from apps.stammdaten.models import Artikel, Artikeltyp, Kategorie, Lieferant, Steuersatz, Systemplatz, Systemvorlage
from apps.stammdaten.pc_systeme_api import SYSTEME

REIHENFOLGE = ["GEHAEUSE","NETZTEIL", "MAINBOARD", "CPU", "KUEHLER", "RAM", "SSD", "GPU", "OS"]


class Probelauf(Exception):
    pass


def _lieferant(text):
    treffer = list(Lieferant.objects.filter(Q(kurzname__iexact=text) | Q(name1__iexact=text) | Q(nummer=text)))
    if not treffer:
        treffer = list(Lieferant.objects.filter(name1__iexact=f"{text} GmbH"))
    if len(treffer) != 1:
        raise CommandError(f"Lieferant „{text}“ nicht eindeutig gefunden ({len(treffer)} Treffer) – bitte mit --lieferant <Nummer> angeben.")
    return treffer[0]


def _kategorie(name):
    treffer = list(Kategorie.objects.filter(name=name))
    if len(treffer) != 1:
        raise CommandError(f"Shop-Kategorie „{name}“ nicht eindeutig gefunden ({len(treffer)} Treffer).")
    return treffer[0]


def anlegen(lieferant, windows, stdout=None) -> list:
    """Legt fehlende Vorlagen an und stellt sie zusammen; Vorlagen mit dem früheren Namen („Gaming-PC Ryzen 5 – 03“) werden auf den
    neuen Namen umbenannt (Wunsch des Nutzers 15.12.2026), sonst bleibt Vorhandenes unverändert.
    Rückgabe: Liste (Vorlage, Ergebnis); Ergebnis None = unverändert vorhanden, sonst mit „umbenannt“ bei Umbenennung."""
    ergebnis = []
    for d in SYSTEME:
        vorhanden = (Systemvorlage.objects.filter(name=d["name"]).first()
                     or Systemvorlage.objects.filter(name=d["alter_name"]).first())
        if vorhanden:
            if vorhanden.name == d["name"] and vorhanden.namensmuster == d["muster"]:
                ergebnis.append((vorhanden, None))
                continue
            vorhanden.name, vorhanden.namensmuster = d["name"], d["muster"]
            vorhanden.full_clean()
            vorhanden.save(update_fields=["name", "namensmuster"])
            e = systeme.zusammenstellen(vorhanden)  # neue Bezeichnung am Systemartikel; die gewählten Teile bleiben
            vorhanden.refresh_from_db()
            ergebnis.append((vorhanden, {**e, "umbenannt": True}))
            continue
        v = Systemvorlage(name=d["name"], aktiv=True, im_shop=False, kategorie=_kategorie(d["kategorie"]),
                          preisart=Systemvorlage.Preisart.MARGE, preiswert=Decimal("20"), lieferant=lieferant, ein_lieferant=True,
                          namensmuster=d["muster"])
        v.full_clean()
        v.save()
        for art, (kat, stich, aus, ek_min, ek_max) in d["plaetze"].items():
            p = Systemplatz(vorlage=v, art=art, reihenfolge=REIHENFOLGE.index(art), lieferanten_kategorien=kat,
                            stichwoerter="\n".join(stich), ausschluss="\n".join(aus), ek_min=Decimal(ek_min), ek_max=Decimal(ek_max))
            p.full_clean()
            p.save()
        Systemplatz.objects.create(vorlage=v, art=Systemplatz.Art.OS, reihenfolge=REIHENFOLGE.index("OS"), artikel=windows)
        e = systeme.zusammenstellen(v)
        v.refresh_from_db()  # der Systemartikel (G-Nummer) entsteht beim Zusammenstellen an einer frisch geladenen Vorlage
        ergebnis.append((v, e))
    return ergebnis


class Command(BaseCommand):
    help = "Legt die 40 PC-Systeme (Ryzen 5/7, Intel i5/i7) aus der API-Preisliste an – offline, „im Shop“ bleibt aus."

    def add_arguments(self, parser):
        parser.add_argument("--probe", action="store_true", help="Nur zeigen, was entstünde; nichts speichern.")
        parser.add_argument("--lieferant", default="API", help="Kurzname, Name oder Nummer des Lieferanten (Vorgabe: API).")
        parser.add_argument("--windows", default="21882", help="Artikelnummer des Windows-Artikels (Typ A, Vorgabe: 21882).")

    def handle(self, *args, **opt):
        lieferant = _lieferant(opt["lieferant"])
        windows = Artikel.objects.filter(nummer=opt["windows"], typ=Artikeltyp.A).first()
        if windows is None:
            raise CommandError(f"Windows-Artikel {opt['windows']} (Typ A) nicht gefunden.")
        satz = (Steuersatz.standard().prozent if Steuersatz.standard() else Decimal("19")) / 100
        self.stdout.write(f"Lieferant: {lieferant} · Windows: {windows.nummer} – {windows.bezeichnung}"
                          f"{' · PROBELAUF, nichts wird gespeichert' if opt['probe'] else ''}")
        try:
            with transaction.atomic():
                liste = anlegen(lieferant, windows)
                self._bericht(liste, satz)
                if opt["probe"]:
                    raise Probelauf
        except Probelauf:
            self.stdout.write(self.style.WARNING("Probelauf – alles zurückgenommen."))

    def _bericht(self, liste, satz):
        ziele = {d["name"]: d["ziel"] for d in SYSTEME}
        nummern, fehlt = [], 0
        for v, e in liste:
            nr = v.artikel.nummer if v.artikel_id else "–"
            titel = v.artikel.bezeichnung if v.artikel_id else v.name
            if e is None:
                self.stdout.write(f"{nr:>8}  {titel}: schon vorhanden, unverändert")
                nummern.append(nr)
                continue
            if e["vk"] is not None:
                brutto = (e["vk"] * (1 + satz)).quantize(Decimal("0.01"))
                was = "umbenannt · " if e.get("umbenannt") else ""
                self.stdout.write(f"{nr:>8}  {titel}: {was}{brutto:>8.2f} € brutto (Ziel {ziele[v.name]} €) · {e['meldung']}")
            else:
                fehlt += 1
                self.stdout.write(self.style.WARNING(f"{nr:>8}  {titel}: {e['meldung']}"))
            nummern.append(nr)
        self.stdout.write("")
        self.stdout.write("Artikelnummern: " + ", ".join(nummern))
        if fehlt:
            self.stdout.write(self.style.WARNING(f"{fehlt} System(e) unvollständig – Meldung an der Vorlage prüfen."))
