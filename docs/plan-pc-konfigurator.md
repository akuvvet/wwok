# Plan: PC-Systeme mit wählbarem Gehäuse („Wahlplatz“)

Stand: 17.12.2026 · umgesetzt in Version 0.62.23 · Shop: Shopware 6

Abweichung bei der Umsetzung: Die Auswahl ist keine Katalogregel, sondern eine Liste eigener Gehäuseartikel (Verwaltung → Gehäuseauswahl), weil die Bilder an diesen Artikeln hängen. EK und Bestand kommen aus deren Preislisteneinträgen; führt kein Lieferant das Gehäuse, zählen Lagerbestand und EK des Typ-A-Artikels (Wunsch des Nutzers 17.12.2026).

## Ziel
Bei PC-Systemen (Typ G aus einer Systemvorlage) kann der Kunde im Shop statt des Standardgehäuses ein anderes Gehäuse wählen und zahlt den Preisunterschied. Beispiel: Standardgehäuse VK 20 €, gewähltes Gehäuse VK 40 € → System wird um den Unterschied teurer.

## Umsetzung (Vorschlag)
1. **Wahlplatz in der Systemvorlage**
   - Der Platz „Gehäuse“ erhält zusätzlich eine Auswahlliste. Die Liste kommt aus einer Katalogregel, z. B. „Gehäuse ATX, mit Bestand, bis 120 € EK“.
   - Der Standard ist das günstigste Gehäuse der Liste. Es steckt im Grundpreis wie bisher.
2. **Aufpreis**
   - Aufpreis = Regel-VK des gewählten Gehäuses − Regel-VK des Standardgehäuses, beide nach der Marge der Vorlage (`regel_vk`).
   - Damit bleibt die Kalkulation einheitlich mit dem Gruppenpreis (Version 0.62.20).
3. **Shop (Shopware-Varianten)**
   - Das System wird Hauptartikel mit Varianten, Eigenschaft „Gehäuse“.
   - Jede Variante hat eigene Nummer (z. B. `25018-G2`), eigenen Preis, das Bild des Gehäuses und eigenen Bestand.
   - Bestand je Variante: kleinster Lieferantenbestand der Teile mit diesem Gehäuse (Regel wie beim System selbst).
4. **Bestellung**
   - WaWOK erkennt die Variante an der Nummer und tauscht im Auftrag das Gehäuse in der Systemposition aus.
   - EK, Lager und Bestellung beim Lieferanten stimmen dann.
5. **Später**
   - Dasselbe Prinzip für RAM, SSD und Grafikkarte möglich.
   - Ab zwei Wahlplätzen wächst die Variantenzahl stark (5 Gehäuse × 4 SSD = 20 Varianten je System). Dann wäre ein eigener Konfigurator mit Auswahlfeldern besser.

## Entscheidungen des Nutzers (17.12.2026)
1. Höchstens 6 Gehäuse je System wählbar.
2. Auswahlliste je Formfaktor (ATX/mATX), damit nur passende Gehäuse wählbar sind.
3. Nur Aufpreise: Der Standard ist immer das günstigste Gehäuse, kein Abschlag.
4. Gehäusebilder: der Nutzer hat eigene Bilder, sie hängen schon an den Gehäuseartikeln in WaWOK. Die Variante nimmt das Hauptbild des Gehäuseartikels.

## Betroffene Teile (zur Orientierung)
- `apps/stammdaten/systeme.py` (Zusammenstellen, Preis, Bestand je Variante)
- `apps/stammdaten/models.py` (Systemplatz: Auswahlregel, Migration nötig)
- `apps/shop/` (Varianten anlegen und abgleichen, Bestellung auf Variante abbilden)
- Tests für Aufpreis, Variantenbestand und Bestellübernahme
