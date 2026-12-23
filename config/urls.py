from django.contrib import admin
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from core import api, voice_views

router = DefaultRouter()
for name, (model, access, readonly) in api.RESOURCES.items():
    router.register(name, api.make_viewset(model, access, readonly), basename=name)
urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/provider-events/", api.ProviderEventView.as_view()),
    path("api/v1/auth/login/", api.LoginView.as_view()),
    path("api/v1/auth/accept-invite/", api.AcceptInvitationView.as_view()),
    path("api/v1/auth/session/", api.SessionView.as_view()),
    path("api/v1/auth/sessions/", api.SessionsView.as_view()),
    path("api/v1/assistant/turns/", api.AssistantTurnView.as_view()),
    path("api/v1/voice/route/", voice_views.VoiceRouteView.as_view()),
    path("api/v1/voice/calls/<uuid:call_id>/turns/", voice_views.VoiceCallTurnView.as_view()),
    path("api/v1/voice/calls/<uuid:call_id>/turns/stream/", voice_views.VoiceCallTurnStreamView.as_view()),
    *[
        path(f"api/v1/voice/calls/<uuid:call_id>/{action}/", voice_views.VoiceCallActionView.as_view(action=action))
        for action in voice_views.VoiceCallActionView.ACTIONS
    ],
    path("api/v1/voice/recordings/", voice_views.VoiceRecordingStartView.as_view()),
    path("api/v1/voice/recordings/complete/", voice_views.VoiceRecordingCompleteView.as_view()),
    path("api/v1/voice/status/", voice_views.VoiceStatusView.as_view()),
    path("api/v1/voice/events/", voice_views.VoiceEventView.as_view()),
    path("api/v1/voice/calls/<uuid:call_id>/transfer-result/", voice_views.VoiceTransferResultView.as_view()),
    path("api/v1/voice/reconcile/", voice_views.VoiceReconcileView.as_view()),
    path("api/v1/read/<str:name>/", api.ReadView.as_view()),
    path("api/v1/commands/<str:name>/", api.CommandView.as_view()),
    path("api/v1/events/", api.EventsView.as_view()),
    path("api/v1/export/", api.ExportView.as_view()),
    path("api/v1/", include(router.urls)),
    path("api/schema/", SpectacularAPIView.as_view(), name="schema"),
    path("api/docs/", SpectacularSwaggerView.as_view(url_name="schema")),
    path("health/", api.HealthView.as_view()),
    path("ready/", api.ReadinessView.as_view()),
]
