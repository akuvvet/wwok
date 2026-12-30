from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.urls import include, path

from apps.kern import auswertungen as kern_auswertungen
from apps.kern import kennzahlen as kern_kennzahlen
from apps.kern import listen as kern_listen
from apps.kern import filterspeicher as kern_filter
from apps.kern import schnellsuche as kern_schnellsuche
from apps.kern import views as kern_views

admin.site.site_header = "WaWOK Warenwirtschaft"
admin.site.site_title = "WaWOK"
admin.site.index_title = "Verwaltung"

# Kein Passwort-Reset per Mail: er wäre ohne Anmeldung erreichbar und liefe nicht über den Mailserver einer Firma.
# Vergessene Passwörter setzt ein Admin in der Verwaltung neu.
konto = [
    path("login/", auth_views.LoginView.as_view(), name="login"),
    path("logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("password_change/", auth_views.PasswordChangeView.as_view(), name="password_change"),
    path("password_change/done/", auth_views.PasswordChangeDoneView.as_view(), name="password_change_done"),
    path("listenansicht/", kern_listen.listenansicht, name="listenansicht"),
    path("filter/<str:liste>/", kern_filter.filter_speichern, name="filter_speichern"),
    path("filter/<str:liste>/<int:filter_id>/", kern_filter.filter_aendern, name="filter_aendern"),
    path("schnellsuche/", kern_schnellsuche.schnellsuche, name="schnellsuche"),
]

urlpatterns = [
    path("verwaltung/", admin.site.urls),
    path("konto/", include(konto)),
    path("verkauf/", include("apps.verkauf.urls")),
    path("lager/", include("apps.lager.urls")),
    path("finanzen/", include("apps.finanzen.urls")),
    path("werkstatt/", include("apps.werkstatt.urls")),
    path("einkauf/", include("apps.einkauf.urls")),
    path("esd/", include("apps.esd.urls")),
    path("shop/", include("apps.shop.urls")),
    path("stammdaten/", include("apps.stammdaten.urls")),
    path("favicon.ico", kern_views.favicon, name="favicon"),
    path("heute/", kern_views.heute_dran, name="heute"),
    path("auswertungen/", kern_auswertungen.auswertungen, name="auswertungen"),
    path("kennzahlen/", kern_kennzahlen.kennzahlen, name="kennzahlen"),
    path("", kern_views.dashboard, name="dashboard"),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
