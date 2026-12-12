from django.urls import path
from . import plans

urlpatterns = [
    path("",plans.Catalog.as_view()),
    path("catalog/",plans.PublicCatalog.as_view()),
    path("companies/",plans.Companies.as_view()),
    path("assignments/<uuid:company_id>/",plans.Assignment.as_view()),
    path("current/",plans.CurrentPlan.as_view()),
]
