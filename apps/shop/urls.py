from django.urls import path

from . import views

app_name = "shop"

urlpatterns = [
    path("", views.uebersicht, name="uebersicht"),
    path("<int:shop_id>/bestellungen/", views.bestellungen, name="bestellungen"),
    path("<int:shop_id>/abgleich/", views.abgleich, name="abgleich"),
    path("<int:shop_id>/artikeldaten/", views.artikeldaten, name="artikeldaten"),
    path("<int:shop_id>/kategorien/", views.kategorien, name="kategorien"),
    path("<int:shop_id>/katalog/", views.katalog, name="katalog"),
]
