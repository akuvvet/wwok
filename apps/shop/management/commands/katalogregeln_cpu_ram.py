"""
Katalogregeln für CPUs und Arbeitsspeicher anlegen (Auftrag 17.12.2026): je Typ, Sockel bzw. Speichertyp und Lieferant eine Regel.

Kategorie im Shop wie vom Nutzer vorgegeben (Nummern der WaWOK-Kategorien):
  Komponenten › CPUs › CPU-INTEL › CPU-SKT-1200 (10410111) / CPU-SKT-1700 (10410112)
  Komponenten › CPUs › CPU-AMD › CPU-SKT-AM4 (10410124) / CPU-SKT-AM5 (10410126)
  Komponenten › Speichermodule › DDR4 (1041114) / DDR5 (1041115); Notebook-RAM (SO-DIMM) hat eine eigene Kategorie
  und bleibt aus diesen Regeln draußen.

Ohne --anlegen nur Vorschau: je Regel die Treffer in der Preisliste und die Kategorien des Lieferanten, damit man sieht,
ob die Kategorie-Stichwörter passen. Vorhandene Regeln (gleicher Name im Shop) bleiben unverändert.
Doppelte Produkte entstehen nicht: Gleiche Herstellernummer bei mehreren Lieferanten oder Regeln wird nur einmal
angeboten (günstigster EK), eigene Artikel online gehen vor (siehe apps/shop/katalog.py).

Beispiel:
    python manage.py katalogregeln_cpu_ram --shop 1 --lieferant KOSATEC --lieferant API              # Vorschau
    python manage.py katalogregeln_cpu_ram --shop 1 --lieferant KOSATEC --lieferant API --anlegen    # anlegen
"""
from collections import Counter
from decimal import Decimal as D

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.shop.katalog import treffer
from apps.shop.models import KatalogRegel, Shop
from apps.stammdaten.models import Kategorie, Lieferant, Preislistenartikel

CPU_KATEGORIEN = "CPU\nProzessor"
RAM_KATEGORIEN = ""  # Kosatec führt Speicher ohne Kategorie; Hersteller, DDRx und Größe grenzen genug ab
RAM_HERSTELLER = "Corsair\nKingston\nInnovation\nG.Skill"
NOTEBOOK_RAM = ["SO-DIMM", "SODIMM", "SO DIMM", "SODDR", "SO DDR", "SO-DDR", "Notebook"]
SERVER_RAM = ["RDIMM", "Registered"]  # auch LRDIMM
FILTERFELDER = ["lieferanten_kategorien", "hersteller", "einschluss", "ausschluss"]

KAT = {"1200": "10410111", "1700": "10410112", "AM4": "10410124", "AM5": "10410126", "DDR4": "1041114", "DDR5": "1041115"}


def _amd(stufe, sockel):
    """Ryzen-Stufe auf AM4 (Serien 3000/4000/5000) bzw. AM5 (7000/8000/9000); „AM4“/„AM5“ in der Bezeichnung zählt auch."""
    serien = "345" if sockel == "AM4" else "789"
    einschluss = [f"Ryzen {stufe} + {sockel}"] + [f"Ryzen {stufe} {s}" for s in serien]
    return "\n".join(einschluss), "AMD", "AM5" if sockel == "AM4" else "AM4"


def _intel(stufe, sockel):
    """Core i-Stufe nach Generation: 10./11. Gen = Sockel 1200, 12.–14. Gen = Sockel 1700 (z. B. „i5-14400F“, „Core i5 14400F“)."""
    generationen = ["10", "11"] if sockel == "1200" else ["12", "13", "14"]
    return "\n".join(f"i{stufe}{t}{g}" for g in generationen for t in ("-", " ")), "Intel", ""


def _gb(groesse):
    """Größe mit und ohne Leerzeichen."""
    return [f"{groesse}GB", f"{groesse} GB"]


def _ram(ddr, groesse, groesser, kit_teil):
    """Einschluss DDRx + Größe; Ausschluss: größere Riegel/Kits (z. B. „32GB (2x16GB)“ ist kein 16-GB-Artikel) und Notebook-RAM."""
    einschluss = "\n".join(f"{ddr} + {g}" for g in _gb(groesse))
    ausschluss = [g for gr in groesser for g in _gb(gr)] + [f"2x{kit_teil}", f"2 x {kit_teil}"] + NOTEBOOK_RAM + SERVER_RAM
    return einschluss, RAM_HERSTELLER, "\n".join(ausschluss)


# Name, Kategorie im Shop, (Einschluss, Hersteller, Ausschluss), EK ab, EK bis, Aufschlag %
# EK-Spannen nach Marktpreisen Mitte Dezember 2026 (Geizhals, hardwaredealz, Monsterdealz-RAM-Tracker; VK brutto / 1,19 / 1,08,
# etwa 10 % Luft nach unten und oben). Aufschlag 15 % bei günstigen, 10 % bei teuren Typen (Vorgabe des Nutzers).
CPU_SPANNE = {"Ryzen 5": (D("85"), D("200"), D("15")), "Ryzen 7": (D("105"), D("360"), D("10")), "Ryzen 9": (D("210"), D("500"), D("10")),
              "i5": (D("80"), D("215"), D("15")), "i7": (D("165"), D("300"), D("10")), "i9": (D("280"), D("390"), D("10"))}
TYPEN = [(f"CPU AMD Ryzen {s} {sockel}", KAT[sockel], _amd(s, sockel), *CPU_SPANNE[f"Ryzen {s}"])
         for s in (5, 7, 9) for sockel in ("AM4", "AM5")] + \
        [(f"CPU Intel i{s} {sockel}", KAT[sockel], _intel(s, sockel), *CPU_SPANNE[f"i{s}"])
         for s in (5, 7, 9) for sockel in ("1200", "1700")] + [
    ("DDR4 8GB", KAT["DDR4"], _ram("DDR4", 8, [16, 32, 48, 64, 128], 8), D("45"), D("85"), D("15")),
    ("DDR4 16GB", KAT["DDR4"], _ram("DDR4", 16, [32, 64, 128], 16), D("85"), D("145"), D("15")),
    ("DDR4 32GB", KAT["DDR4"], _ram("DDR4", 32, [64, 96, 128], 32), D("160"), D("260"), D("10")),
    ("DDR5 16GB", KAT["DDR5"], _ram("DDR5", 16, [32, 64, 128], 16), D("175"), D("310"), D("10")),
    ("DDR5 32GB", KAT["DDR5"], _ram("DDR5", 32, [64, 96, 128], 32), D("330"), D("585"), D("10")),
    ("DDR5 64GB", KAT["DDR5"], _ram("DDR5", 64, [96, 128, 192], 64), D("570"), D("1200"), D("10")),
]


def _lieferant(text):
    treffer_ = Lieferant.objects.filter(Q(kurzname__iexact=text) | Q(nummer=text) | Q(name1__iexact=text))
    if treffer_.count() != 1:
        treffer_ = Lieferant.objects.filter(name1__icontains=text)
    if treffer_.count() != 1:
        raise CommandError(f"Lieferant „{text}“ nicht eindeutig gefunden ({treffer_.count()} Treffer).")
    return treffer_.get()


def kategorien():
    """Nummer → Kategorie; fehlt eine, bricht der Befehl ab."""
    gefunden = {k.nummer: k for k in Kategorie.objects.filter(nummer__in=KAT.values())}
    fehlt = [n for n in KAT.values() if n not in gefunden]
    if fehlt:
        raise CommandError(f"Kategorien fehlen in WaWOK: {', '.join(fehlt)}")
    return gefunden


def regeln(shop, lieferanten):
    """Die Regeln (ungespeichert), je Lieferant und Typ."""
    kat = kategorien()
    ergebnis = []
    for lf in lieferanten:
        for name, nummer, (einschluss, hersteller, ausschluss), ek_min, ek_max, aufschlag in TYPEN:
            ergebnis.append(KatalogRegel(
                shop=shop, name=f"{name} ({lf.kurz})"[:100], lieferant=lf, einschluss=einschluss, hersteller=hersteller,
                ausschluss=ausschluss, lieferanten_kategorien=CPU_KATEGORIEN if name.startswith("CPU") else RAM_KATEGORIEN,
                ek_min=ek_min, ek_max=ek_max, aufschlag=aufschlag, kategorie=kat[nummer]))
    return ergebnis


class Command(BaseCommand):
    help = "Katalogregeln für CPUs (Ryzen 5/7/9 AM4/AM5, i5/i7/i9 1200/1700) und Arbeitsspeicher (DDR4/DDR5) anlegen; ohne --anlegen nur Vorschau"

    def add_arguments(self, parser):
        parser.add_argument("--shop", required=True, help="ID oder Name des Shops")
        parser.add_argument("--lieferant", action="append", required=True, help="Kurzname, Nummer oder Name; mehrfach möglich")
        parser.add_argument("--anlegen", action="store_true", help="Regeln wirklich anlegen (sonst nur Vorschau)")
        parser.add_argument("--aktualisieren", action="store_true",
                            help="bei vorhandenen Regeln die Filter (Lieferanten-Kategorien, Hersteller, Ein-/Ausschluss) neu setzen; "
                                 "EK-Spanne, Aufschlag, Kategorie im Shop und alles andere bleiben")

    def handle(self, *args, **o):
        shop = Shop.objects.filter(Q(name__iexact=o["shop"]) | (Q(pk=o["shop"]) if o["shop"].isdigit() else Q(pk=None))).first()
        if shop is None:
            raise CommandError(f"Shop „{o['shop']}“ nicht gefunden.")
        lieferanten = [_lieferant(t) for t in o["lieferant"]]
        for k in kategorien().values():
            if not k.wirksam_online:
                self.stdout.write(self.style.WARNING(f"Kategorie „{k}“ ist nicht online – Regeln dazu wirken erst, wenn sie online ist."))
        self.stdout.write(f"Shop: {shop.name}")
        for lf in lieferanten:  # Kategorien des Lieferanten, in denen CPUs bzw. Speicher stehen
            qs = Preislistenartikel.objects.filter(lieferant=lf, bezeichnung__iregex=r"ryzen|i[579]-|core i[579]|ddr[45]")
            zaehler = Counter(qs.values_list("kategorie", flat=True))
            self.stdout.write(f"\n{lf.kurz}: Kategorien mit Ryzen/Core i/DDR in der Preisliste: "
                              + (", ".join(f"{k or '(leer)'} ({n})" for k, n in zaehler.most_common(12)) or "keine"))
        vorhanden = {r.name: r for r in shop.katalogregeln.all()}
        neu, geaendert = [], []
        self.stdout.write("")
        for r in regeln(shop, lieferanten):
            r.full_clean()
            alt = vorhanden.get(r.name)
            if alt is None:
                status, zeige = "neu", r
                neu.append(r)
            elif any(getattr(alt, f) != getattr(r, f) for f in FILTERFELDER):
                for f in FILTERFELDER:
                    setattr(alt, f, getattr(r, f))
                status, zeige = "vorhanden, Filter neu", alt  # Treffer mit den neuen Filtern
                geaendert.append(alt)
            else:
                status, zeige = "vorhanden, bleibt", alt
            self.stdout.write(f"{zeige.name:34} EK {zeige.ek_min}–{zeige.ek_max} €, +{zeige.aufschlag} %  Treffer: {treffer(zeige).count():4}  "
                              f"→ {zeige.kategorie.name}  [{status}]")
        speichern = o["anlegen"] or o["aktualisieren"]
        if not speichern:
            self.stdout.write(self.style.WARNING(f"\nVorschau – nichts gespeichert. {len(neu)} Regeln neu (mit --anlegen anlegen), "
                                                 f"{len(geaendert)} mit neuen Filtern (mit --aktualisieren übernehmen)."))
            return
        with transaction.atomic():
            if o["anlegen"]:
                for r in neu:
                    r.save()
            if o["aktualisieren"]:
                for r in geaendert:
                    r.save(update_fields=FILTERFELDER + ["geaendert_am"])  # EK-Spanne, Aufschlag usw. von Hand geändert: bleiben
        self.stdout.write(self.style.SUCCESS(f"\n{len(neu) if o['anlegen'] else 0} Katalogregeln angelegt, "
                                             f"{len(geaendert) if o['aktualisieren'] else 0} aktualisiert."))
