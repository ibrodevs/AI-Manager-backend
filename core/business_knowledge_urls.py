from django.urls import path
from . import business_knowledge as kb, business_service_import_views as imports

urlpatterns = [
    path("entries/", kb.Entries.as_view()),
    path("entries/<uuid:entry_id>/", kb.Entry.as_view()),
    path("entries/<uuid:entry_id>/archive/", kb.Archive.as_view()),
    path("documents/preview/", kb.Preview.as_view()),
    path("documents/upload/", kb.Upload.as_view()),
    path("services/import/", kb.ImportServices.as_view()),
    path("services/imports/columns/", imports.ServiceImportColumns.as_view()),
    path("services/imports/preview/", imports.ServiceImportPreview.as_view()),
    path("services/imports/", imports.ServiceImportCollection.as_view()),
    path("services/imports/<uuid:import_id>/", imports.ServiceImportDetail.as_view()),
    path("published/", kb.Published.as_view()),
    path("questionnaire/", kb.QuestionnaireTransfer.as_view()),
    path("questionnaire/applicability/", kb.Applicability.as_view()),
    path("staff/<uuid:staff_id>/transfer/", kb.StaffTransfer.as_view()),
    path("history/", kb.History.as_view()),
    path("compare/<int:version>/", kb.Compare.as_view()),
]
