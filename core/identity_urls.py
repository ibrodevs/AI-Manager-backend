from django.urls import path
from . import identity_views as v

urlpatterns = [
    path("channels/", v.ChannelsView.as_view()),
    path("register/", v.RegisterView.as_view()),
    path("register/complete/", v.RegisterCompleteView.as_view()),
    path("login-code/start/", v.CodeLoginStartView.as_view()),
    path("login-code/complete/", v.CodeLoginCompleteView.as_view()),
    path("password-reset/start/", v.ResetStartView.as_view()),
    path("password-reset/complete/", v.ResetCompleteView.as_view()),
    path("mfa/enroll/", v.MFAEnrollView.as_view()),
    path("mfa/verify/", v.MFAVerifyView.as_view()),
    path("refresh/", v.RefreshView.as_view()),
    path("profile/", v.ProfileView.as_view()),
    path("contact/start/", v.ProfileContactStartView.as_view()),
    path("contact/complete/", v.ProfileContactCompleteView.as_view()),
    path("password/", v.PasswordView.as_view()),
    path("photo/", v.PhotoView.as_view()),
    path("sessions/<uuid:session_id>/", v.RevokeSessionView.as_view()),
]
