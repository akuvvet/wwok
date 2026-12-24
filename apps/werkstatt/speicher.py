"""Ablage der Reparaturfotos.

Die Fotos sind intern und liegen deshalb NICHT unter MEDIA_ROOT (das liefert der Webserver ohne Anmeldung aus), sondern unter
settings.PRIVAT_ROOT, wie die Preislisten (apps/einkauf/ablage.py). Ausgeliefert werden sie nur über die angemeldete Ansicht
werkstatt:foto."""
import os

from django.conf import settings
from django.core.files.storage import FileSystemStorage


class PrivatSpeicher(FileSystemStorage):
    """Wie der normale Dateispeicher, aber unter PRIVAT_ROOT (bei jedem Zugriff neu gelesen, damit Tests ihn umbiegen können)."""

    @property
    def base_location(self):
        return str(settings.PRIVAT_ROOT)

    @property
    def location(self):
        return os.path.abspath(self.base_location)

    def url(self, name):
        raise ValueError("Reparaturfotos haben keine öffentliche Adresse.")


def foto_speicher():
    return PrivatSpeicher()
