"""Gruppen „alles oder nichts“ neu verteilen, wenn sich Bestand oder Bestellungen ändern (siehe models.gruppen_reservierung)."""
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import Lagerbewegung, gruppen_reservierung_vormerken


@receiver([post_save, post_delete], sender=Lagerbewegung, dispatch_uid="wwok_gruppen_lager")
def _lager_geaendert(sender, instance, **kwargs):
    gruppen_reservierung_vormerken(instance.mandant_id)


def _beleg_mandant(position):
    from apps.verkauf.models import Beleg
    beleg = position._state.fields_cache.get("beleg")
    if beleg is not None:
        return beleg.mandant_id
    return Beleg.objects.filter(pk=position.beleg_id).values_list("mandant_id", flat=True).first()


def verbinden():
    from apps.verkauf.models import Beleg, Position

    @receiver([post_save, post_delete], sender=Position, dispatch_uid="wwok_gruppen_position", weak=False)
    def _position_geaendert(sender, instance, **kwargs):
        gruppen_reservierung_vormerken(_beleg_mandant(instance))

    @receiver([post_save, post_delete], sender=Beleg, dispatch_uid="wwok_gruppen_beleg", weak=False)
    def _beleg_geaendert(sender, instance, **kwargs):
        gruppen_reservierung_vormerken(instance.mandant_id)
