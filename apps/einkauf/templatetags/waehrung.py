"""Währungsauswahl für Rechnungen und Gutschriften des Lieferanten (Wunsch des Nutzers 08.12.2026)."""
from django import template

from apps.stammdaten.models import Waehrung

register = template.Library()


@register.simple_tag
def waehrungen():
    return Waehrung.choices
