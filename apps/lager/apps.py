from django.apps import AppConfig


class LagerConfig(AppConfig):
    name = "apps.lager"
    verbose_name = "Lager"

    def ready(self):
        from . import signale
        signale.verbinden()
