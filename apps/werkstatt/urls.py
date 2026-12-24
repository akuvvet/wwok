from django.urls import path

from . import views

app_name = "werkstatt"

urlpatterns = [
    path("", views.liste, name="liste"),
    path("annahme/", views.annahme, name="annahme"),
    path("reklamation/<int:beleg_id>/", views.reklamation, name="reklamation"),
    path("<int:reparatur_id>/", views.detail, name="detail"),
    path("<int:reparatur_id>/status/", views.status, name="status"),
    path("<int:reparatur_id>/position/", views.position, name="position"),
    path("<int:reparatur_id>/position/<int:position_id>/loeschen/", views.position_loeschen, name="position_loeschen"),
    path("<int:reparatur_id>/rechnung/", views.rechnung, name="rechnung"),
    path("<int:reparatur_id>/garantie-buchen/", views.garantie_buchen, name="garantie_buchen"),
    path("<int:reparatur_id>/notiz/", views.notiz, name="notiz"),
    path("<int:reparatur_id>/schein/<str:art>/", views.schein, name="schein"),
    path("<int:reparatur_id>/kostenvoranschlag/", views.kostenvoranschlag, name="kostenvoranschlag"),
    path("<int:reparatur_id>/fotos/", views.fotos, name="fotos"),
    path("<int:reparatur_id>/fotos/<int:foto_id>/", views.foto, name="foto"),
    path("<int:reparatur_id>/fotos/<int:foto_id>/vorschau/", views.foto, {"vorschau": True}, name="foto_vorschau"),
    path("<int:reparatur_id>/fotos/<int:foto_id>/loeschen/", views.foto_loeschen, name="foto_loeschen"),
    # einzige Seite ohne Anmeldung (Statuslink für den Kunden): zeigt nur den Stand, siehe views.kundenstatus
    path("status/<str:token>/", views.kundenstatus, name="kundenstatus"),
]
