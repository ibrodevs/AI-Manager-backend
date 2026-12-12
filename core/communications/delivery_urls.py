from django.urls import path
from . import notification_views as v

urlpatterns = [
    path("notifications/", v.NotificationFeedView.as_view()),
    path("notifications/preferences/", v.NotificationSettingsView.as_view()),
    path("notifications/rules/", v.NotificationRulesView.as_view()),
    path("notifications/history/", v.NotificationHistoryView.as_view()),
    path("worker/health/", v.WorkerHealthView.as_view()),
]
