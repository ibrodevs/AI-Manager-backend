from django.urls import path

from . import views

urlpatterns = [
    path("templates/", views.Templates.as_view()),
    path("sessions/", views.Start.as_view()),
    path("session/", views.Session.as_view()),
    path("session/actions/", views.Action.as_view()),
    path("session/result/", views.Result.as_view()),
    path("session/result/shared/", views.Shared.as_view()),
    path("admin/templates/", views.AdminTemplates.as_view()),
    path("admin/templates/<slug:slug>/", views.AdminTemplate.as_view()),
    path("admin/review/lookup/", views.ReviewLookup.as_view()),
    path("admin/review/", views.Review.as_view()),
    path("transfer/preview/", views.TransferPreview.as_view()),
    path("transfer/", views.Transfer.as_view()),
]
