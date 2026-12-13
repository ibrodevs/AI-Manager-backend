from django.urls import path

from . import access_views as v
from .console_settings import ConsoleSettings

urlpatterns = [
    path("control/me/", v.InternalMe.as_view()),
    path("control/settings/", ConsoleSettings.as_view()),
    path("control/dashboard/", v.InternalDashboard.as_view()),
    path("control/companies/", v.InternalCompanies.as_view()),
    path("control/companies/<uuid:company_id>/", v.InternalCompany.as_view()),
    path("control/companies/<uuid:company_id>/history/", v.CompanyHistory.as_view()),
    path("control/companies/<uuid:company_id>/plan/", v.CompanyPlanSnapshot.as_view()),
    path("control/accounts/", v.InternalAccounts.as_view()),
    path("control/accounts/<int:user_id>/memberships/", v.AccountMemberships.as_view()),
    path("control/accounts/<int:user_id>/state/", v.InternalAccountState.as_view()),
    path("control/accounts/<int:user_id>/sessions/revoke/", v.InternalAccountRevoke.as_view()),
    path("control/accounts/<int:user_id>/roles/", v.InternalAccountRoles.as_view()),
    path("control/integrations/", v.InternalIntegrations.as_view()),
    path("control/audit/", v.InternalAudit.as_view()),
]
