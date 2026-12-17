"""
Katalogregeln für CPUs und Arbeitsspeicher anlegen (Auftrag 17.12.2026): je Typ und Lieferant eine Regel.

Ohne --anlegen nur Vorschau: je Regel die Treffer in der Preisliste und die Kategorien des Lieferanten, damit man sieht,
ob die Kategorie-Stichwörter passen. Vorhandene Regeln (gleicher Name im Shop) bleiben unverändert.
Doppelte Produkte entstehen nicht: Gleiche Herstellernummer bei mehreren Lieferanten oder Regeln wird nur einmal
angeboten (günstigster EK), eigene Artikel online gehen vor (siehe apps/shop/katalog.py).

Beispiel:
    python manage.py katalogregeln_cpu_ram --shop 1 --lieferant KOSATEC --lieferant API \\
        --kategorie-cpu "Prozessoren" --kategorie-ram "Arbeitsspeicher"            # Vorschau
    ... dieselben Angaben mit --anlegen                                             # anlegen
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
RAM_KATEGORIEN = "Speicher\nRAM\nDIMM"
RAM_HERSTELLER = "Corsair\nKingston\nInnovation\nG.Skill"


def _gb(groesse):
    """Bezeichnung enthält DDRx und die Größe, mit oder ohne Leerzeichen."""
    return [f"{groesse}GB", f"{groesse} GB"]


def _ram(ddr, groesse, groesser, kit_teil):
    """Einschluss DDRx + Größe; Ausschluss: größere Riegel/Kits (z. B. „32GB (2x16GB)“ ist kein 16-GB-Artikel)."""
    einschluss = "\n".join(f"{ddr} + {g}" for g in _gb(groesse))
    ausschluss = [g for gr in groesser for g in _gb(gr)] + [f"2x{kit_teil}", f"2 x {kit_teil}"]
    return einschluss, RAM_HERSTELLER, "\n".join(ausschluss)


# Name, Shop-Kategorie (cpu/ram), Einschluss, Hersteller, Ausschluss, EK ab, EK bis, Aufschlag %
# EK-Spannen nach Marktpreisen Mitte Dezember 2026 (Geizhals, hardwaredealz, Monsterdealz-RAM-Tracker; VK brutto / 1,19 / 1,08,
# etwa 10 % Luft nach unten und oben). Aufschlag 15 % bei günstigen, 10 % bei teuren Typen (Vorgabe des Nutzers).
TYPEN = [
    ("CPU AMD Ryzen 5", "cpu", "Ryzen 5", "AMD", "", D("85"), D("200"), D("15")),
    ("CPU AMD Ryzen 7", "cpu", "Ryzen 7", "AMD", "", D("105"), D("360"), D("10")),
    ("CPU AMD Ryzen 9", "cpu", "Ryzen 9", "AMD", "", D("210"), D("500"), D("10")),
    ("CPU Intel i5", "cpu", "Core i5\ni5-", "Intel", "", D("80"), D("215"), D("15")),
    ("CPU Intel i7", "cpu", "Core i7\ni7-", "Intel", "", D("165"), D("300"), D("10")),
    ("CPU Intel i9", "cpu", "Core i9\ni9-", "Intel", "", D("280"), D("390"), D("10")),
    ("DDR4 8GB", "ram", *_ram("DDR4", 8, [16, 32, 48, 64, 128], 8), D("45"), D("85"), D("15")),
    ("DDR4 16GB", "ram", *_ram("DDR4", 16, [32, 64, 128], 16), D("85"), D("145"), D("15")),
    ("DDR4 32GB", "ram", *_ram("DDR4", 32, [64, 96, 128], 32), D("160"), D("260"), D("10")),
    ("DDR5 16GB", "ram", *_ram("DDR5", 16, [32, 64, 128], 16), D("175"), D("310"), D("10")),
    ("DDR5 32GB", "ram", *_ram("DDR5", 32, [64, 96, 128], 32), D("330"), D("585"), D("10")),
    ("DDR5 64GB", "ram", *_ram("DDR5", 64, [96, 128, 192], 64), D("570"), D("1200"), D("10")),
]


def _lieferant(text):
    treffer_ = Lieferant.objects.filter(Q(kurzname__iexact=text) | Q(nummer=text) | Q(name1__iexact=text))
    if treffer_.count() != 1:
        treffer_ = Lieferant.objects.filter(name1__icontains=text)
    if treffer_.count() != 1:
        raise CommandError(f"Lieferant „{text}“ nicht eindeutig gefunden ({treffer_.count()} Treffer).")
    return treffer_.get()


def _kategorie(text):
    treffer_ = Kategorie.objects.filter(Q(nummer=text) | Q(name__iexact=text) | (Q(pk=text) if text.isdigit() else Q(pk=None)))
    if treffer_.count() != 1:
        raise CommandError(f"Kategorie „{text}“ nicht eindeutig gefunden ({treffer_.count()} Treffer).")
    return treffer_.get()


def regeln(shop, lieferanten, kategorien):
    """Die Regeln (ungespeichert), je Lieferant und Typ."""
    ergebnis = []
    for lf in lieferanten:
        for name, art, einschluss, hersteller, ausschluss, ek_min, ek_max, aufschlag in TYPEN:
            ergebnis.append(KatalogRegel(
                shop=shop, name=f"{name} ({lf.kurz})"[:100], lieferant=lf, einschluss=einschluss, hersteller=hersteller,
                ausschluss=ausschluss, lieferanten_kategorien=CPU_KATEGORIEN if art == "cpu" else RAM_KATEGORIEN,
                ek_min=ek_min, ek_max=ek_max, aufschlag=aufschlag, kategorie=kategorien[art]))
    return ergebnis


class Command(BaseCommand):
    help = "Katalogregeln für CPUs (Ryzen 5/7/9, i5/i7/i9) und Arbeitsspeicher (DDR4/DDR5) anlegen; ohne --anlegen nur Vorschau"

    def add_arguments(self, parser):
        parser.add_argument("--shop", required=True, help="ID oder Name des Shops")
        parser.add_argument("--lieferant", action="append", required=True, help="Kurzname, Nummer oder Name; mehrfach möglich")
        parser.add_argument("--kategorie-cpu", required=True, help="Kategorie im Shop für CPUs (Nummer, Name oder ID)")
        parser.add_argument("--kategorie-ram", required=True, help="Kategorie im Shop für Arbeitsspeicher (Nummer, Name oder ID)")
        parser.add_argument("--anlegen", action="store_true", help="Regeln wirklich anlegen (sonst nur Vorschau)")

    def handle(self, *args, **o):
        shop = Shop.objects.filter(Q(name__iexact=o["shop"]) | (Q(pk=o["shop"]) if o["shop"].isdigit() else Q(pk=None))).first()
        if shop is None:
            raise CommandError(f"Shop „{o['shop']}“ nicht gefunden.")
        lieferanten = [_lieferant(t) for t in o["lieferant"]]
        kategorien = {"cpu": _kategorie(o["kategorie_cpu"]), "ram": _kategorie(o["kategorie_ram"])}
        for k in kategorien.values():
            if not k.wirksam_online:
                self.stdout.write(self.style.WARNING(f"Kategorie „{k}“ ist nicht online – Regeln dazu wirken erst, wenn sie online ist."))
        self.stdout.write(f"Shop: {shop.name}")
        for lf in lieferanten:  # Kategorien des Lieferanten, in denen CPUs bzw. Speicher stehen
            qs = Preislistenartikel.objects.filter(lieferant=lf).filter(
                Q(bezeichnung__iregex=r"ryzen|core i[579]") | Q(bezeichnung__iregex=r"ddr[45]"))
            zaehler = Counter(qs.values_list("kategorie", flat=True))
            self.stdout.write(f"\n{lf.kurz}: Kategorien mit Ryzen/Core i/DDR in der Preisliste: "
                              + (", ".join(f"{k or '(leer)'} ({n})" for k, n in zaehler.most_common(12)) or "keine"))
        vorhanden = set(shop.katalogregeln.values_list("name", flat=True))
        neu = []
        self.stdout.write("")
        for r in regeln(shop, lieferanten, kategorien):
            r.full_clean()
            status = "vorhanden, bleibt" if r.name in vorhanden else "neu"
            self.stdout.write(f"{r.name:32} EK {r.ek_min}–{r.ek_max} €, +{r.aufschlag} %  Treffer: {treffer(r).count():4}  [{status}]")
            if r.name not in vorhanden:
                neu.append(r)
        if not o["anlegen"]:
            self.stdout.write(self.style.WARNING(f"\nVorschau – nichts angelegt. {len(neu)} Regeln neu; mit --anlegen anlegen."))
            return
        with transaction.atomic():
            for r in neu:
                r.save()
        self.stdout.write(self.style.SUCCESS(f"\n{len(neu)} Katalogregeln angelegt."))
