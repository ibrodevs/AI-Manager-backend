from django.urls import path
from . import business_clinic as clinic

urlpatterns = [
    path("overview/", clinic.Overview.as_view()),
    path("patients/", clinic.Patients.as_view()),
    path("directory/<str:section>/", clinic.DirectoryCreate.as_view()),
    path("directory/<str:section>/<uuid:pk>/", clinic.DirectoryUpdate.as_view()),
    path("tickets/", clinic.Issue.as_view()),
    path("tickets/<uuid:pk>/<str:action>/", clinic.TicketAction.as_view()),
    path("wait/", clinic.JoinWait.as_view()),
    path("wait/<uuid:pk>/<str:action>/", clinic.WaitAction.as_view()),
]
