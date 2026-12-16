"""
40 Komplettsysteme aus der API-Preisliste (Auftrag des Nutzers 15.12.2026), angelegt mit `manage.py pc_systeme_anlegen`.

Grundlage: Marktauswertung des Nutzers (Shop-Vergleich Dezember 2026) und die API-Preise vom 15.12.2026.
- Preisbildung: Marge 20 % vom VK auf den API-EK, ohne Montage; Windows = eigener Artikel 21882 (MS Windows 11 Pro).
- Bis etwa 2.000 € AM4/LGA1700 mit DDR4 (DDR5 ist der größte Kostentreiber), darüber DDR5.
- Zielpreise brutto: Ryzen 5 815–1.490 €, Ryzen 7 1.149–2.350 €, Intel i5 1.090–1.490 €, Intel i7 1.590–2.890 € (je 10 Stufen).
  Der echte Preis entsteht beim Zusammenstellen aus dem aktuellen EK und folgt der Preisliste.
- Gehäuse nicht fest (Wunsch des Nutzers), „im Shop anbieten“ bleibt aus – das Häkchen setzt der Nutzer selbst.

Je Platz: (Kategorie des Lieferanten, Pflicht-Stichwörter, Ausschluss-Stichwörter, EK ab, EK bis). Der günstigste Treffer gewinnt;
die EK-Spanne hält den Ersatz in derselben Klasse, wenn ein Teil ausfällt.
"""

# ---- Bausteine -------------------------------------------------------------------------------------------------------
GEHAEUSE = {
    "einfach": ("Gehäuse", ["Midi"], [], 20, 35),  # Inter-Tech IT-2815
    "mesh": ("Gehäuse", ["Midi"], [], 40, 55),  # XPG Valor Mesh
    "premium": ("Gehäuse", ["Midi"], [], 60, 75),  # Cougar DuoFace Pro
}
NETZTEIL = {
    "550": ("Netzteil", ["550W"], [], 30, 45),
    "650": ("Netzteil", ["650W"], [], 35, 50),
    "750": ("Netzteil", ["750W"], [], 55, 70),  # 80+ Bronze/Gold
    "850": ("Netzteil", ["850W"], [], 65, 85),
}
KUEHLER = {
    "36s": ("Kühler", ["Freezer 36"], ["A-RGB"], 12, 16),  # ARCTIC Freezer 36-S (AM4/AM5/1700/1851)
    "36": ("Kühler", ["Freezer 36"], ["36-S", "A-RGB"], 17, 21),  # ARCTIC Freezer 36
    "aio360": ("Kühler", ["Liquid Freezer III Pro 360"], [], 55, 72),
}
MAINBOARD = {
    "a520": ("Mainboards AMD", ["A520", "AM4"], ["ITX"], 40, 55),
    "b550": ("Mainboards AMD", ["B550", "AM4"], ["ITX", "B550I"], 70, 95),
    "a620": ("Mainboards AMD", ["A620", "AM5"], ["ITX", "A620AI"], 55, 75),
    "b650": ("Mainboards AMD", ["B650", "AM5"], ["B650E", "ITX", "B650I"], 85, 125),
    "h610d4": ("Mainboards INTEL", ["H610", "DDR4"], ["Barebone", "JPT", "H610T", "H610I"], 50, 80),
    "b760d4": ("Mainboards INTEL", ["B760", "DDR4"], ["Barebone"], 70, 100),
    "b860": ("Mainboards", ["B860", "DDR5"], ["Barebone", "Deskmini", "ITX", "B860-I"], 70, 105),
}
CPU = {
    "8500G": ("CPUs", ["Ryzen 5", "8500G"], ["PRO"], 85, 115),
    "8600G": ("CPUs", ["Ryzen 5", "8600G"], ["PRO"], 125, 160),
    "5500": ("CPUs", ["Ryzen 5", "5500"], ["5500GT"], 70, 90),
    "5600": ("CPUs", ["Ryzen 5", "5600"], ["5600X", "5600GT", "5600T"], 88, 120),
    "5600XT": ("CPUs", ["Ryzen 5", "5600XT"], [], 120, 145),
    "5700X": ("CPUs", ["Ryzen 7", "5700X"], [], 110, 140),
    "5800X": ("CPUs", ["Ryzen 7", "5800X"], ["X3D", "5800XT"], 160, 195),
    "7700": ("CPUs", ["Ryzen 7", "7700"], ["7700X"], 140, 175),
    "12400F": ("CPUs", ["i5", "12400F"], [], 115, 140),
    "14400F": ("CPUs", ["i5", "14400F"], [], 120, 170),
    "225F": ("CPUs", ["Ultra 5", "225F"], [], 115, 140),
    "12700KF": ("CPUs", ["i7", "12700KF"], [], 165, 215),
    "14700F": ("CPUs", ["i7", "14700F"], [], 255, 300),
    "14700K": ("CPUs", ["i7", "14700K"], ["14700KF"], 275, 320),
    "270K": ("CPUs", ["Ultra 7", "270K"], [], 250, 290),
}
RAM = {
    "d4_16": ("Speichermodule", ["DDR4", "16GB", "2x8GB"], ["SO DDR", "ECC"], 100, 135),
    "d4_32": ("Speichermodule", ["DDR4", "32GB", "2x16GB"], ["SO DDR", "ECC"], 195, 260),
    "d5_16": ("Speichermodule", ["DDR5", "16GB"], ["SO DDR", "ECC"], 180, 260),
    "d5_32": ("Speichermodule", ["DDR5", "32GB", "2x16GB"], ["SO DDR", "ECC"], 490, 600),
}
SSD = {
    "500": ("", ["SSD", "500GB", "NVMe"], ["2230", "2242", "SO "], 60, 95),
    "1tb": ("", ["SSD", "1TB", "NVMe"], ["2230", "2242", "SO "], 100, 140),
}
GPU = {
    "3050_6": ("Grafikkarten NVIDIA", ["3050", "6GB"], [], 250, 300),
    "3050_8": ("Grafikkarten NVIDIA", ["3050", "8GB"], [], 295, 380),
    "5060": ("Grafikkarten NVIDIA", ["5060", "8GB"], ["TI"], 470, 600),
    "5060ti_8": ("Grafikkarten NVIDIA", ["5060", "TI", "8GB"], [], 510, 620),
    "9060xt_8": ("Grafikkarten AMD", ["9060", "8GB"], [], 485, 610),
    "9070gre": ("Grafikkarten AMD", ["9070", "GRE"], [], 650, 720),
    "9070": ("Grafikkarten AMD", ["9070", "16GB"], ["XT", "GRE"], 790, 860),
    "9070xt": ("Grafikkarten AMD", ["9070", "XT"], ["GRE"], 920, 1000),
    "5070": ("Grafikkarten NVIDIA", ["5070", "12GB"], ["TI", "ZBOX", "ROG", "Lenovo"], 850, 920),
}

KATEGORIE = {"R5": "AMD Ryzen 5", "R7": "AMD Ryzen 7", "I5": "Intel Core-i5", "I7": "Intel Core-i7"}
NAME = {"R5": "Ryzen 5", "R7": "Ryzen 7", "I5": "Intel Core i5", "I7": "Intel Core i7"}


MUSTER = "PC System {CPU_KURZ}%s / {RAM_KURZ} / {SSD_KURZ} / {GPU_KURZ} / {OS_KURZ} / {OFFICE_KURZ}"


def _s(klasse, nr, cpu, board, ram, ssd, gpu, netzteil, gehaeuse, kuehler, ziel, titel, zusatz=""):
    """Ein System; ziel = geplanter Preis brutto bei den API-Preisen vom 15.12.2026 (nur zur Kontrolle).
    titel = Bezeichnung des Systemartikels („PC System …“, Wunsch des Nutzers 15.12.2026: kurzer Name wie „PC System AMD Home Plus“,
    die Teile stehen als Liste darunter). titel bleibt der Name der Vorlage.
    Bezeichnung des Artikels ab 16.12.2026 aus den Teilen (Wunsch des Nutzers): „PC System AMD Ryzen 5 5500 / DDR4 16GB / SSD 500GB /
    RTX 5060 8GB / Win 11 Pro“; wechselt ein Teil, folgt der Name. zusatz unterscheidet sonst gleich lautende Systeme (z. B. „B760“)."""
    art = "Gaming-PC" if gpu else "Office-PC"
    return {"klasse": klasse, "name": f"PC System {titel}", "alter_name": f"{art} {NAME[klasse]} – {nr:02d}",
            "kategorie": KATEGORIE[klasse], "ziel": ziel,
            "muster": MUSTER % (f" {zusatz}" if zusatz else ""),
            "plaetze": {"GEHAEUSE": GEHAEUSE[gehaeuse], "NETZTEIL": NETZTEIL[netzteil], "MAINBOARD": MAINBOARD[board], "CPU": CPU[cpu],
                        "KUEHLER": KUEHLER[kuehler], "RAM": RAM[ram], "SSD": SSD[ssd], **({"GPU": GPU[gpu]} if gpu else {})}}


SYSTEME = [
    # Ryzen 5: 815 … 1.490 €
    _s("R5", 1, "8500G", "a620", "d5_16", "1tb", None, "550", "mesh", "36s", 828, "AMD Ryzen 5 8500G Office"),
    _s("R5", 2, "8600G", "a620", "d5_16", "1tb", None, "550", "mesh", "36s", 885, "AMD Ryzen 5 8600G Office"),
    _s("R5", 3, "5500", "a520", "d4_16", "500", "3050_6", "550", "einfach", "36s", 944, "AMD Ryzen 5 5500 RTX 3050"),
    _s("R5", 4, "5600", "a520", "d4_16", "1tb", "3050_6", "550", "einfach", "36s", 1040, "AMD Ryzen 5 5600 RTX 3050"),
    _s("R5", 5, "5600", "a520", "d4_16", "1tb", "3050_8", "650", "mesh", "36s", 1143, "AMD Ryzen 5 5600 RTX 3050 8GB"),
    _s("R5", 6, "5600", "a520", "d4_32", "1tb", "3050_6", "650", "mesh", "36s", 1213, "AMD Ryzen 5 5600 RTX 3050 32GB RAM"),
    _s("R5", 7, "5500", "a520", "d4_16", "500", "5060", "650", "einfach", "36s", 1280, "AMD Ryzen 5 5500 RTX 5060"),
    _s("R5", 8, "5500", "a520", "d4_16", "1tb", "9060xt_8", "650", "einfach", "36s", 1366, "AMD Ryzen 5 5500 RX 9060 XT"),
    _s("R5", 9, "5600", "b550", "d4_16", "1tb", "5060", "650", "mesh", "36s", 1441, "AMD Ryzen 5 5600 RTX 5060"),
    _s("R5", 10, "5600XT", "b550", "d4_16", "1tb", "5060", "650", "mesh", "36s", 1494, "AMD Ryzen 5 5600XT RTX 5060"),
    # Ryzen 7: 1.149 … 2.350 €
    _s("R7", 1, "5700X", "b550", "d4_16", "1tb", "3050_6", "650", "mesh", "36s", 1150, "AMD Ryzen 7 5700X RTX 3050"),
    _s("R7", 2, "5700X", "b550", "d4_32", "1tb", "3050_6", "650", "mesh", "36s", 1291, "AMD Ryzen 7 5700X RTX 3050 32GB RAM"),
    _s("R7", 3, "5700X", "a520", "d4_16", "1tb", "5060", "650", "mesh", "36s", 1436, "AMD Ryzen 7 5700X RTX 5060"),
    _s("R7", 4, "5700X", "a520", "d4_32", "1tb", "5060", "650", "mesh", "36s", 1577, "AMD Ryzen 7 5700X RTX 5060 32GB RAM"),
    _s("R7", 5, "7700", "b650", "d5_16", "1tb", "5060", "650", "mesh", "36s", 1663, "AMD Ryzen 7 7700 RTX 5060 DDR5"),
    _s("R7", 6, "5800X", "b550", "d4_32", "1tb", "5060ti_8", "750", "mesh", "36", 1795, "AMD Ryzen 7 5800X RTX 5060 Ti"),
    _s("R7", 7, "5800X", "b550", "d4_32", "1tb", "9070gre", "750", "mesh", "36", 2005, "AMD Ryzen 7 5800X RX 9070 GRE"),
    _s("R7", 8, "5700X", "b550", "d4_32", "1tb", "9070", "750", "mesh", "36s", 2131, "AMD Ryzen 7 5700X RX 9070"),
    _s("R7", 9, "5700X", "b550", "d4_32", "1tb", "5070", "750", "mesh", "36s", 2216, "AMD Ryzen 7 5700X RTX 5070"),
    _s("R7", 10, "5700X", "b550", "d4_32", "1tb", "9070xt", "750", "mesh", "36s", 2323, "AMD Ryzen 7 5700X RX 9070 XT"),
    # Intel i5: 1.090 … 1.490 €
    _s("I5", 1, "12400F", "h610d4", "d4_16", "1tb", "3050_6", "550", "einfach", "36s", 1091, "Intel Core i5-12400F RTX 3050"),
    _s("I5", 2, "12400F", "b760d4", "d4_16", "1tb", "3050_6", "650", "mesh", "36s", 1155, "Intel Core i5-12400F RTX 3050 Plus", "B760"),
    _s("I5", 3, "14400F", "b760d4", "d4_16", "1tb", "3050_8", "650", "einfach", "36s", 1209, "Intel Core i5-14400F RTX 3050 8GB"),
    _s("I5", 4, "12400F", "h610d4", "d4_32", "1tb", "3050_6", "550", "einfach", "36s", 1233, "Intel Core i5-12400F RTX 3050 32GB RAM"),
    _s("I5", 5, "225F", "b860", "d5_16", "1tb", "3050_6", "650", "einfach", "36s", 1244, "Intel Core Ultra 5 225F RTX 3050 DDR5"),
    _s("I5", 6, "14400F", "b760d4", "d4_32", "1tb", "3050_6", "650", "mesh", "36s", 1306, "Intel Core i5-14400F RTX 3050 32GB RAM"),
    _s("I5", 7, "12400F", "h610d4", "d4_16", "500", "5060", "650", "einfach", "36s", 1362, "Intel Core i5-12400F RTX 5060"),
    _s("I5", 8, "12400F", "h610d4", "d4_16", "1tb", "5060", "650", "einfach", "36s", 1427, "Intel Core i5-12400F RTX 5060 Plus"),
    _s("I5", 9, "14400F", "b760d4", "d4_16", "1tb", "5060", "650", "einfach", "36s", 1465, "Intel Core i5-14400F RTX 5060"),
    _s("I5", 10, "14400F", "b760d4", "d4_16", "1tb", "9060xt_8", "650", "einfach", "36s", 1486, "Intel Core i5-14400F RX 9060 XT"),
    # Intel i7 (inkl. Core Ultra 7): 1.590 … 2.890 €
    _s("I7", 1, "12700KF", "b760d4", "d4_16", "1tb", "5060", "750", "mesh", "36", 1599, "Intel Core i7-12700KF RTX 5060"),
    _s("I7", 2, "12700KF", "b760d4", "d4_32", "1tb", "5060", "750", "mesh", "36", 1740, "Intel Core i7-12700KF RTX 5060 32GB RAM"),
    _s("I7", 3, "14700F", "b760d4", "d4_32", "1tb", "5060", "750", "mesh", "36", 1872, "Intel Core i7-14700F RTX 5060 32GB RAM"),
    _s("I7", 4, "12700KF", "b760d4", "d4_32", "1tb", "9070gre", "750", "mesh", "36", 2008, "Intel Core i7-12700KF RX 9070 GRE"),
    _s("I7", 5, "14700F", "b760d4", "d4_32", "1tb", "9070gre", "750", "mesh", "36", 2139, "Intel Core i7-14700F RX 9070 GRE"),
    _s("I7", 6, "12700KF", "b760d4", "d4_32", "1tb", "5070", "750", "mesh", "36", 2306, "Intel Core i7-12700KF RTX 5070"),
    _s("I7", 7, "14700F", "b760d4", "d4_32", "1tb", "5070", "750", "mesh", "36", 2438, "Intel Core i7-14700F RTX 5070"),
    _s("I7", 8, "14700F", "b760d4", "d4_32", "1tb", "9070xt", "850", "premium", "aio360", 2653, "Intel Core i7-14700F RX 9070 XT"),
    _s("I7", 9, "14700K", "b760d4", "d4_32", "1tb", "9070xt", "850", "premium", "aio360", 2685, "Intel Core i7-14700K RX 9070 XT"),
    _s("I7", 10, "270K", "b860", "d5_32", "1tb", "5070", "750", "mesh", "36", 2873, "Intel Core Ultra 7 270K Plus RTX 5070 DDR5"),
]
