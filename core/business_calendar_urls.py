from django.urls import path
from . import business_calendar as views

urlpatterns = [
    path("options/", views.CalendarOptions.as_view()),
    path("resources/", views.CalendarResources.as_view()),
    path("slots/", views.CalendarSlots.as_view()),
    path("bookings/", views.CalendarBookings.as_view()),
    path("bookings/<uuid:pk>/", views.CalendarBooking.as_view()),
    path("bookings/<uuid:pk>/status/", views.CalendarBookingStatus.as_view()),
    path("bookings/<uuid:pk>/history/", views.CalendarHistory.as_view()),
    path("exceptions/", views.CalendarExceptions.as_view()),
    path("exceptions/<uuid:pk>/", views.CalendarExceptionDelete.as_view()),
    path("schedules/<str:target>/<uuid:pk>/", views.CalendarSchedule.as_view()),
    path("rules/", views.CalendarRules.as_view()),
]
