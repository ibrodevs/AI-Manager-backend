from django.urls import path

from .marketing import PublicIntake, StaffIntake

urlpatterns = [
    path("intake/", PublicIntake.as_view(), name="public-marketing-intake"),
    path("requests/", StaffIntake.as_view(), name="staff-marketing-requests"),
]
