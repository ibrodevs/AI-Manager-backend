from django.urls import path
from . import widget

urlpatterns = [
    path("widget/settings/", widget.Settings.as_view(), name="widget-settings"),
    path("widget/availability/", widget.Availability.as_view(), name="widget-availability"),
    path("widget/public/<uuid:public_id>/", widget.PublicMetadata.as_view(), name="widget-public-home"),
    path("widget/public/<uuid:public_id>/session/", widget.PublicSession.as_view(), name="widget-public-session"),
    path("widget/public/<uuid:public_id>/history/", widget.PublicHistory.as_view(), name="widget-public-history"),
    path("widget/public/<uuid:public_id>/messages/", widget.PublicMessage.as_view(), name="widget-public-message"),
    path("widget/public/<uuid:public_id>/receipt/", widget.PublicReceipt.as_view(), name="widget-public-receipt"),
    path("widget/public/<uuid:public_id>/finish/", widget.PublicFinish.as_view(), name="widget-public-finish"),
    path("widget/public/<uuid:public_id>/files/<uuid:obj>/", widget.PublicFile.as_view(), name="widget-public-file"),
    path("widget/public/<uuid:public_id>/logo/", widget.PublicLogo.as_view(), name="widget-public-logo"),
]
