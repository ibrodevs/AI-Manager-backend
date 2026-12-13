from django.urls import path
from . import support as api

urlpatterns=[
    path("client/",api.ClientTickets.as_view()),
    path("client/<uuid:pk>/",api.ClientTicket.as_view()),
    path("client/<uuid:pk>/reply/",api.ClientReply.as_view()),
    path("client/<uuid:pk>/action/",api.ClientTicketAction.as_view()),
    path("client/<uuid:pk>/files/<uuid:file_id>/",api.ClientTicketFile.as_view()),
    path("internal/",api.InternalTickets.as_view()),
    path("internal/<uuid:pk>/",api.InternalTicket.as_view()),
    path("internal/<uuid:pk>/reply/",api.InternalReply.as_view()),
    path("internal/<uuid:pk>/action/",api.InternalTicketAction.as_view()),
    path("internal/<uuid:pk>/files/<uuid:file_id>/",api.InternalTicketFile.as_view()),
    path("specialists/",api.Specialists.as_view()),
    path("help/",api.SupportHelp.as_view()),
    path("status/",api.SupportStatus.as_view()),
]
