from django.urls import path
from . import business_onboarding as b

urlpatterns = [
    path("", b.WizardView.as_view()),
    path("submit/", b.SubmitView.as_view()),
    path("assistant/versions/", b.AssistantVersionsView.as_view()),
]
