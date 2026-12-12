from django.urls import path
from .analytics_views import AnalyticsView, AnalyticsExport

urlpatterns = [
    path("analytics/", AnalyticsView.as_view(), name="platform5-analytics"),
    path("analytics/export/", AnalyticsExport.as_view(), name="platform5-analytics-export"),
]
