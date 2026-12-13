from django.urls import path
from . import business_crm as crm

urlpatterns = [
    path("contacts/", crm.ContactList.as_view()),
    path("contacts/duplicates/", crm.ContactDuplicates.as_view()),
    path("contacts/merge-preview/", crm.ContactMergePreview.as_view()),
    path("contacts/merge/", crm.ContactMerge.as_view()),
    path("contacts/import-preview/", crm.ContactImportPreview.as_view()),
    path("contacts/import/", crm.ContactImport.as_view()),
    path("contacts/export/", crm.ContactExport.as_view()),
    path("contacts/<uuid:pk>/", crm.ContactDetail.as_view()),
    path("contacts/<uuid:pk>/comments/", crm.ContactNoteView.as_view()),
    path("contacts/<uuid:pk>/restore/", crm.ContactRestore.as_view()),
    path("contacts/<uuid:pk>/history/", crm.ContactHistory.as_view()),
    path("leads/", crm.LeadList.as_view()),
    path("leads/export/", crm.LeadExport.as_view()),
    path("leads/<uuid:pk>/", crm.LeadDetail.as_view()),
    path("leads/<uuid:pk>/comments/", crm.LeadNoteView.as_view()),
    path("leads/<uuid:pk>/files/", crm.LeadFiles.as_view()),
    path("leads/<uuid:pk>/files/<uuid:file_id>/", crm.LeadFileDownload.as_view()),
    path("statuses/", crm.Statuses.as_view()),
    path("assignees/", crm.AssigneeOptions.as_view()),
]
