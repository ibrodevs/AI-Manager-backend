from django.contrib import admin
from django.urls import path, include
from rest_framework.routers import DefaultRouter
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from core import api, voice_views, platform_access, google_oauth

router = DefaultRouter()
for name, (model, access, readonly) in api.RESOURCES.items():
    router.register(name, api.make_viewset(model, access, readonly), basename=name)
urlpatterns = [
    path("admin/", admin.site.urls),
    path("api/v1/auth/google/start/", google_oauth.GoogleStart.as_view()),
    path("api/v1/auth/google/complete/", google_oauth.GoogleComplete.as_view()),
    path("api/v1/auth/", include("core.identity_urls")),
    path("api/v1/org/", include("core.organization_urls")),
    path("api/v1/platform-management/", include("core.platform5.urls")),
    path("api/v1/platform/me/", platform_access.PlatformMe.as_view()),
    path("api/v1/platform/staff/<int:user_id>/departments/", platform_access.StaffDepartments.as_view()),
    path("api/v1/business/onboarding/", include("core.business_onboarding_urls")),
    path("api/v1/business/knowledge/", include("core.business_knowledge_urls")),
    path("api/v1/business/crm/", include("core.business_crm_urls")),
    path("api/v1/business/calendar/", include("core.business_calendar_urls")),
    path("api/v1/business/clinic/", include("core.business_clinic_urls")),
    path("api/v1/communications/", include("core.communications.delivery_urls")),
    path("api/v1/communications/", include("core.communications.phone_urls")),
    path("api/v1/communications/", include("core.communications.inbox_urls")),
    path("api/v1/communications/", include("core.communications.widget_urls")),
    path("api/v1/communications/channels/", include("core.communications.channels_urls")),
    path("api/v1/communications/sync/", include("core.communications.sync_urls")),
    path("api/v1/provider-events/", api.ProviderEventView.as_view()),
    path("api/v1/auth/login/", api.LoginView.as_view()),
    path("api/v1/auth/accept-invite/", api.AcceptInvitationView.as_view()),
    path("api/v1/auth/session/", api.SessionView.as_view()),
    path("api/v1/auth/sessions/", api.SessionsView.as_view()),
    path("api/v1/ai-gateway/", include("core.gateway6.urls")),
    path("api/v1/demonstration/", include("core.demonstration.urls")),
    path("api/v1/assistant/turns/", api.AssistantTurnView.as_view()),
    path("api/v1/voice/route/", voice_views.VoiceRouteView.as_view()),
    path("api/v1/voice/calls/<uuid:call_id>/turns/", voice_views.VoiceCallTurnView.as_view()),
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
