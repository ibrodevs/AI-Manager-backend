from django.urls import path
from . import inbox_api as api

urlpatterns=[
    path("inbox/",api.InboxList.as_view()),
    path("inbox/assignees/",api.InboxAssignees.as_view()),
    path("inbox/<uuid:pk>/",api.InboxDetail.as_view()),
    path("inbox/<uuid:pk>/read/",api.InboxReadView.as_view()),
    path("inbox/<uuid:pk>/reply/",api.InboxReply.as_view()),
    path("inbox/<uuid:pk>/action/",api.InboxActionsView.as_view()),
    path("inbox/<uuid:pk>/lead/",api.InboxLeadView.as_view()),
    path("inbox/<uuid:pk>/files/<uuid:file_id>/",api.InboxFileView.as_view()),
]
