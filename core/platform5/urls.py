from django.urls import include, path

from .incidents import IncidentCollection, IncidentTransition

urlpatterns = [
    path("incidents/", IncidentCollection.as_view()),
    path("incidents/<uuid:incident_id>/", IncidentTransition.as_view()),
    path("moderation/", include("core.platform5.moderation_urls")),
    path("plans/", include("core.platform5.plans_urls")),
    path("", include("core.platform5.access_urls")),
    path("", include("core.platform5.analytics_urls")),
    path("support/", include("core.platform5.support_urls")),
    path("marketing/", include("core.platform5.marketing_urls")),
]
