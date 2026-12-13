from django.urls import path
from .analytics_views import AnalyticsView, AnalyticsExport
from .analytics_job_views import ReportCollection, ReportDetail, ReportFile

urlpatterns = [
    path("analytics/", AnalyticsView.as_view(), name="platform5-analytics"),
    path("analytics/export/", AnalyticsExport.as_view(), name="platform5-analytics-export"),
    path("analytics/exports/", ReportCollection.as_view(), name="analytics-jobs"),
    path("analytics/exports/<uuid:report_id>/", ReportDetail.as_view(), name="analytics-job"),
    path("analytics/exports/<uuid:report_id>/file/", ReportFile.as_view(), name="analytics-job-file"),
]
