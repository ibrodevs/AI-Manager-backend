from django.urls import path
from . import organization as org

urlpatterns = [
    path("companies/", org.CompaniesView.as_view()),
    path("company/", org.CompanyView.as_view()),
    path("company/archive/", org.ArchiveCompanyView.as_view()),
    path("company/restore/", org.ArchiveCompanyView.as_view(restore=True)),
    path("company/deletion-request/", org.DeletionRequestView.as_view()),
    path("company/logo/", org.LogoView.as_view()),
    path("branches/", org.BranchesView.as_view()),
    path("branches/<uuid:pk>/", org.BranchView.as_view()),
    path("branches/<uuid:pk>/restore/", org.BranchRestoreView.as_view()),
    path("branches/<uuid:pk>/analytics/", org.BranchAnalyticsView.as_view()),
    path("members/", org.MembersView.as_view()),
    path("members/<uuid:pk>/", org.MemberView.as_view()),
    path("invitations/", org.InvitationsView.as_view()),
    path("invitations/accept/", org.AcceptInvitationView.as_view()),
    path("invitations/<uuid:pk>/", org.InvitationView.as_view()),
    path("options/", org.OptionsView.as_view()),
    path("audit/", org.AuditView.as_view()),
    path("ownership-transfer/", org.OwnershipTransferView.as_view()),
    path("ownership-transfer/confirm/", org.ConfirmOwnershipView.as_view()),
]
