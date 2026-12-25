from django.urls import path

from . import bank_upload, views

app_name = "finanzen"

urlpatterns = [
    path("", views.offene_posten, name="offene_posten"),
    path("beleg/<int:beleg_id>/", views.beleg_op, name="beleg"),
    path("beleg/<int:beleg_id>/zahlung/", views.zahlung_buchen, name="zahlung"),
    path("zahlung/<int:zahlung_id>/storno/", views.zahlung_storno, name="zahlung_storno"),
    path("beleg/<int:beleg_id>/auszahlung/", views.gutschrift_auszahlen, name="gutschrift_auszahlen"),
    path("beleg/<int:beleg_id>/verrechnen/", views.gutschrift_verrechnen, name="gutschrift_verrechnen"),
    path("verrechnung/<int:verrechnung_id>/aufheben/", views.verrechnung_aufheben, name="verrechnung_aufheben"),
    path("beleg/<int:beleg_id>/guthaben/", views.anzahlung_verrechnen, name="anzahlung_verrechnen"),
    path("anzahlung/<int:verrechnung_id>/aufheben/", views.anzahlung_aufheben, name="anzahlung_aufheben"),
    path("kunde/<int:kunde_id>/konto/", views.kontoauszug, name="kontoauszug"),
    path("kunde/<int:kunde_id>/konto/mail/", views.kontoauszug_mail, name="kontoauszug_mail"),
    path("lieferanten/", views.op_lieferanten, name="op_lieferanten"),
    path("zahlungen/lieferanten/", views.zahlungen_lieferanten, name="zahlungen_lieferanten"),
    path("bank/", views.bank, name="bank"),
    path("bank/<int:umsatz_id>/", views.bank_zuordnen, name="bank_zuordnen"),
    path("bank/nachbuchen/", views.bank_nachbuchen, name="bank_nachbuchen"),
    path("bank/upload/<str:kurzname>/", bank_upload.upload, name="bank_upload"),
    path("kassenbuch/", views.kassenbuch, name="kassenbuch"),
    path("lastschrift/", views.lastschrift, name="lastschrift"),
    path("lastschrift/export/", views.lastschrift_export, name="lastschrift_export"),
    path("lastschrift/<int:ls_id>/aufheben/", views.lastschrift_aufheben, name="lastschrift_aufheben"),
    path("datev/", views.datev_export, name="datev"),
    path("datev/belegliste/", views.datev_belegliste, name="datev_belegliste"),
    path("mahnwesen/", views.mahnwesen, name="mahnwesen"),
    path("mahnwesen/erinnern/", views.mahnwesen_erinnern, name="mahnwesen_erinnern"),
    path("mahnwesen/erstellen/", views.mahnungen_erstellen, name="mahnungen_erstellen"),
    path("mahnwesen/sammel/", views.mahnungen_sammel, name="mahnungen_sammel"),
    path("mahnung/<int:mahnung_id>/pdf/", views.mahnung_pdf_ansicht, name="mahnung_pdf"),
    path("mahnung/<int:mahnung_id>/mail/", views.mahnung_mail, name="mahnung_mail"),
]
