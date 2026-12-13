"""The console changes internal presentation only, never underlying authority."""
from datetime import timedelta
from unittest.mock import patch
from uuid import UUID

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.db import connection
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from core.auth import issue_session
from core.models import AccessSession, Company, Membership
from core.platform_access import PREFIX
from .access import company_scope
from .access_models import PlatformConsoleRevision, PlatformIncident, PlatformOperationAudit


ROOT = "/api/v1/platform-management/"
SETTINGS = ROOT + "control/settings/"
DASHBOARD = ROOT + "control/dashboard/"
REGISTRY = ROOT + "incidents/"
DEFAULTS = {
    "incidentPreviewEnabled": False, "incidentPreviewAudience": "owners",
    "incidentPreviewLimit": 3, "incidentOrder": "newest",
}


def client_for(user):
    return APIClient(HTTP_AUTHORIZATION="Bearer " + issue_session(user, True))


class ConsoleSettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_superuser("console-owner@example.invalid")
        cls.second = users.create_superuser("console-other@example.invalid")
        for role in ("support", "engineer", "sales", "finance", "moderator"):
            user = users.create_user(f"console-{role}@example.invalid", is_staff=True)
            user.groups.add(Group.objects.get(name=PREFIX + role))
            setattr(cls, role, user)
        cls.customer = users.create_user("console-tenant@example.invalid")
        company = Company(name="Synthetic tenant")
        with company_scope(company.pk):
            company.save()
            Membership.objects.create(company=company, user=cls.customer, role="owner")

    def setUp(self):
        self.api = client_for(self.owner)

    def write(self, expected=200, client=None, **updates):
        payload = DEFAULTS | {"reason": "OPS-8000", "version": 0} | updates
        result = (client or self.api).patch(SETTINGS, payload, format="json")
        self.assertEqual(result.status_code, expected, result.data)
        return result.data["result"] if expected == 200 else result.data

    def incidents(self):
        # Tied timestamps require a secondary order even when the groups change.
        at = timezone.now()
        with patch("django.utils.timezone.now", return_value=at):
            for index, status in enumerate(("open", "resolved", "in_progress", "resolved"), 1):
                PlatformIncident.objects.create(
                    id=UUID(int=index), signal_key=f"INC-400{index}", component="web", severity="medium",
                    status=status, version={"open": 1, "in_progress": 2, "resolved": 3}[status],
                    resolved_at=at if status == "resolved" else None,
                )

    def test_baseline_does_not_write_and_only_owner_with_recent_mfa_can_change_it(self):
        initial = self.api.get(SETTINGS)
        self.assertEqual(initial.status_code, 200)
        self.assertEqual(initial["Cache-Control"], "private, no-store")
        self.assertEqual(initial.data["result"], DEFAULTS | {"version": 0, "updatedAt": None, "canManage": True})
        for role in ("owner", "engineer", "support", "sales", "finance", "moderator", "customer"):
            client = client_for(getattr(self, role))
            response = client.get(SETTINGS)
            self.assertEqual(response.status_code, 200 if role in ("owner", "engineer") else 403)
            if role == "engineer":
                self.assertFalse(response.data["result"]["canManage"])
            if role != "customer":
                caps = client.get(ROOT + "control/me/").data["result"]["capabilities"]
                self.assertEqual("settings.inspect" in caps, role in ("owner", "engineer"))
                self.assertEqual("settings.manage" in caps, role == "owner")
            if role != "owner":
                self.write(403, client, incidentPreviewEnabled=True)
        AccessSession.objects.filter(user=self.owner).update(mfa_verified_at=timezone.now() - timedelta(minutes=11))
        self.assertEqual(self.write(403, incidentPreviewEnabled=True)["code"], "recent_mfa_required")
        self.assertFalse(PlatformConsoleRevision.objects.exists())
        self.assertFalse(PlatformOperationAudit.objects.filter(action="settings.change").exists())

    def test_rollout_only_narrows_existing_read_access_and_never_hides_the_registry(self):
        self.incidents()
        engineer, support, sales = (client_for(x) for x in (self.engineer, self.support, self.sales))
        baseline = support.get(DASHBOARD).data["result"]
        self.assertNotIn("incidentPreview", baseline)
        self.write(incidentPreviewEnabled=True, incidentPreviewLimit=1)
        visible = self.api.get(DASHBOARD).data["result"]["incidentPreview"]
        self.assertEqual([r["signalKey"] for r in visible], ["INC-4003"])
        for client in (support, engineer):
            self.assertNotIn("incidentPreview", client.get(DASHBOARD).data["result"])
            self.assertEqual(client.get(REGISTRY).data["result"]["total"], 4)
        self.write(version=1, incidentPreviewEnabled=True, incidentPreviewAudience="operators")
        for client in (self.api, support, engineer):
            dashboard = client.get(DASHBOARD).data["result"]
            self.assertEqual([r["signalKey"] for r in dashboard["incidentPreview"]], ["INC-4003", "INC-4001"])
            self.assertEqual(dashboard["incidentCounters"], baseline["incidentCounters"])
        self.assertNotIn("incidentPreview", sales.get(DASHBOARD).data["result"])
        self.assertEqual(sales.get(REGISTRY).status_code, 403)
        self.write(version=2)
        self.assertNotIn("incidentPreview", support.get(DASHBOARD).data["result"])
        self.assertEqual(support.get(REGISTRY).data["result"]["total"], 4)

    def test_registry_order_is_independent_of_preview_and_preserves_pages_and_counts(self):
        self.incidents()
        def page(offset):
            result = self.api.get(REGISTRY, {"limit": 2, "offset": offset}).data["result"]
            self.assertEqual(result["total"], 4)
            self.assertEqual(result["nextOffset"], 2 if offset == 0 else None)
            return [item["signalKey"] for item in result["items"]]
        self.assertEqual(page(0), ["INC-4004", "INC-4003"])
        self.write(incidentOrder="active_first")
        self.assertEqual(page(0), ["INC-4003", "INC-4001"])
        self.assertEqual(page(2), ["INC-4004", "INC-4002"])
        filtered = self.api.get(REGISTRY, {"status": "resolved"}).data["result"]
        self.assertEqual((filtered["total"], filtered["counters"]["total"]), (2, 4))
        self.assertNotIn("incidentPreview", self.api.get(DASHBOARD).data["result"])
        self.write(version=1)
        self.assertEqual(page(0), ["INC-4004", "INC-4003"])

    def test_revisions_stale_writer_noop_reset_and_redacted_audit(self):
        second = client_for(self.second)
        self.assertEqual(second.get(SETTINGS).data["result"]["version"], 0)
        first = self.write(incidentPreviewEnabled=True)
        self.assertTrue(first["updatedAt"])
        self.assertEqual(first["version"], 1)
        self.assertEqual(self.api.get(DASHBOARD).data["result"]["incidentPreview"], [])
        self.assertEqual(self.write(409, second, incidentPreviewLimit=1)["code"], "settings_conflict")
        self.assertEqual(self.write(version=1, incidentPreviewEnabled=True), first)
        reset = self.write(version=1, reason="OPS-8010")
        self.assertEqual(reset["version"], 2)
        self.assertFalse(reset["incidentPreviewEnabled"])
        self.assertEqual(PlatformConsoleRevision.objects.count(), 2)
        actions = list(PlatformOperationAudit.objects.filter(action="settings.change").order_by("pk"))
        self.assertEqual([row.reason for row in actions], ["OPS-8000", "OPS-8010"])
        self.assertEqual(actions[0].metadata["before"], DEFAULTS)
        self.assertEqual(actions[1].metadata["before"], actions[0].metadata["after"])
        self.assertEqual(actions[1].metadata["after"], DEFAULTS)
        self.assertEqual(actions[1].metadata["previousVersion"], 1)
        self.assertNotIn("OPS-", str(second.get(SETTINGS).data))
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT count(*) FROM pg_trigger WHERE tgname='protect_console_revisions' "
                               "AND tgrelid='core_platformconsolerevision'::regclass AND tgenabled='O'")
                self.assertEqual(cursor.fetchone()[0], 1)

    def test_closed_allowlist_and_strict_json_types(self):
        for invalid in ({"extra": "unexpected"}, {"incidentOrder": "unrecognised"}, {"incidentPreviewLimit": 0},
                        {"incidentPreviewLimit": 6}, {"incidentPreviewLimit": True}, {"incidentPreviewLimit": 2.0},
                        {"incidentPreviewEnabled": "false"}, {"incidentPreviewEnabled": 1},
                        {"incidentPreviewAudience": "everyone"}, {"version": False}, {"reason": "short"}):
            with self.subTest(invalid=invalid):
                self.write(400, **invalid)
        incomplete = self.api.patch(SETTINGS, {"version": 0, "reason": "OPS-8000"}, format="json")
        self.assertEqual(incomplete.status_code, 400)
        self.assertFalse(PlatformConsoleRevision.objects.exists())

    def test_audit_failure_rolls_back_the_same_revision(self):
        with patch("core.platform5.console_settings.audit_internal", side_effect=RuntimeError("Synthetic audit fault")):
            with self.assertRaises(RuntimeError):
                self.write(incidentPreviewEnabled=True)
        self.assertFalse(PlatformConsoleRevision.objects.exists())
        self.assertNotIn("incidentPreview", self.api.get(DASHBOARD).data["result"])
