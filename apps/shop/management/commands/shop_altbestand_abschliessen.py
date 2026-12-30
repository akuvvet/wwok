"""Einmaliges Aufräumen im Shop (Auftrag des Nutzers 29.12.2026): offene und in Bearbeitung stehende Bestellungen auf
„Abgeschlossen“, bei bezahlten die Lieferung auf „Versandt“. Ohne --ausfuehren nur Vorschau. Der Shop schickt dazu keine Mails."""
from datetime import date

from django.core.management.base import BaseCommand, CommandError

from apps.shop.models import Shop, ShopBestellung
from apps.shop.services import berechnet
from apps.shop.shopware import ShopFehler, ShopwareClient, hauptlieferung, zahlung_der_bestellung


def zustand(teil) -> str:
    return ((teil or {}).get("stateMachineState") or {}).get("technicalName") or ""


def aenderungen(b: dict) -> tuple:
    """(abschließen?, versenden?) für eine Shop-Bestellung; stornierte bleiben unberührt."""
    if zustand(b) == "cancelled":
        return False, False
    return (zustand(b) in ("open", "in_progress"),
            zustand(zahlung_der_bestellung(b)) == "paid" and zustand(hauptlieferung(b)) in ("open", "shipped_partially"))


class Command(BaseCommand):
    help = "Alte Shop-Bestellungen auf „Abgeschlossen“ und bezahlte auf „Versandt“ setzen (ohne --ausfuehren nur Vorschau)."

    def add_arguments(self, parser):
        parser.add_argument("--shop", type=int, help="ID des Shops; nur nötig bei mehreren aktiven Shops")
        parser.add_argument("--bis", type=date.fromisoformat, help="nur Bestellungen bis zu diesem Tag (JJJJ-MM-TT)")
        parser.add_argument("--nur-berechnete", action="store_true", help="nur Bestellungen, die in WaWOK fertig berechnet sind")
        parser.add_argument("--ausfuehren", action="store_true", help="wirklich ändern")

    def handle(self, shop=None, bis=None, nur_berechnete=False, ausfuehren=False, **opts):
        shops = list(Shop.objects.filter(aktiv=True, **({"pk": shop} if shop else {})))
        if len(shops) != 1:
            raise CommandError("Bitte den Shop mit --shop ID wählen: " + ", ".join(f"{s.pk} = {s.name}" for s in shops)
                               if shops else "Kein aktiver Shop gefunden.")
        client = ShopwareClient(shops[0])
        try:
            daten = client.unerledigte_bestellungen()
        except ShopFehler as fehler:
            raise CommandError(str(fehler))
        bekannt = {sb.shop_id_extern: sb for sb in ShopBestellung.objects.filter(
            shop=shops[0], shop_id_extern__in=[b["id"] for b in daten]).select_related("beleg")}
        plan, zahlen = [], {"abschluss": 0, "versand": 0, "unberechnet": 0}
        for b in daten:
            tag = (b.get("orderDateTime") or b.get("createdAt") or "")[:10]
            abschluss, versand = aenderungen(b)
            if not (abschluss or versand) or (bis and tag > bis.isoformat()):
                continue
            sb = bekannt.get(b["id"])
            fertig = sb is not None and berechnet(sb.beleg)
            if nur_berechnete and not fertig:
                continue
            plan.append((b, abschluss, versand))
            zahlen["abschluss"] += abschluss
            zahlen["versand"] += versand
            zahlen["unberechnet"] += not fertig
            self.stdout.write(f"{b.get('orderNumber', '?')}  {tag}  {b.get('amountTotal')} €  "
                              + " + ".join(t for t, an in (("Abgeschlossen", abschluss), ("Versandt", versand)) if an)
                              + ("" if fertig else "  ACHTUNG: in WaWOK nicht berechnet" if sb else "  ACHTUNG: nicht in WaWOK"))
        self.stdout.write(f"{shops[0].name}: {len(plan)} Bestellungen, {zahlen['abschluss']} auf „Abgeschlossen“, {zahlen['versand']} auf "
                          f"„Versandt“; {zahlen['unberechnet']} davon in WaWOK nicht (fertig) berechnet.")
        if not ausfuehren:
            self.stdout.write("Nur Vorschau, nichts geändert. Mit --ausfuehren wirklich ändern.")
            return
        geaendert, fehler = 0, []
        for b, abschluss, versand in plan:
            try:
                if versand:
                    client.lieferstatus_setzen(hauptlieferung(b)["id"], "ship", mail=False)
                if abschluss:
                    if zustand(b) == "open":  # Shopware erlaubt „Abgeschlossen“ nur aus „In Bearbeitung“
                        client.bestellstatus_setzen(b["id"], "process", mail=False)
                    client.bestellstatus_setzen(b["id"], "complete", mail=False)
                geaendert += 1
            except ShopFehler as f:
                fehler.append(f"{b.get('orderNumber', '?')}: {f}")
                self.stderr.write(fehler[-1])
                if len(fehler) >= 10:
                    self.stderr.write("Zu viele Fehler, abgebrochen. Der Befehl kann gefahrlos wiederholt werden.")
                    break
        self.stdout.write(f"Fertig: {geaendert} Bestellungen geändert, {len(fehler)} Fehler.")
