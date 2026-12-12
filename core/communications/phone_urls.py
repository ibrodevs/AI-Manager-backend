from django.urls import path
from . import phone_views as p

urlpatterns=[
    path("phone/calls/",p.Journal.as_view()),
    path("phone/calls/export/",p.Export.as_view()),
    path("phone/calls/<uuid:pk>/",p.Detail.as_view()),
    path("phone/calls/<uuid:pk>/notes/",p.NoteView.as_view()),
    path("phone/calls/<uuid:pk>/callback/",p.CallbackView.as_view()),
    path("phone/calls/<uuid:pk>/recordings/<uuid:recording>/",p.Download.as_view()),
    path("phone/policies/",p.Policies.as_view()),
    path("phone/policies/<uuid:pk>/",p.PolicyDetail.as_view()),
    path("phone/gateway/route/",p.GatewayRoute.as_view()),
    path("phone/gateway/events/",p.GatewayEvents.as_view()),
    path("phone/fixture/route/",p.SyntheticRoute.as_view()),
    path("phone/fixture/events/",p.SyntheticEvent.as_view()),
    path("phone/fixture/calls/<uuid:pk>/audio/",p.SyntheticAudio.as_view()),
]
