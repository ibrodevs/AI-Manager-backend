"""Synthetic operator workflows for the internal incident register."""
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.test import TestCase
from rest_framework.test import APIClient

from core.auth import issue_session
from core.models import Company, Membership
from core.platform_access import PREFIX
from .access import company_scope
from .access_models import PlatformIncident, PlatformOperationAudit


BASE = "/api/v1/platform-management/"
INCIDENTS = BASE + "incidents/"
SIGNAL = {"signalKey": "INC-12345", "component": "worker", "severity": "high", "reason": "OPS-9876"}


def client_for(user, verified=True):
    return APIClient(HTTP_AUTHORIZATION="Bearer " + issue_session(user, verified))


class PlatformIncidentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_superuser("incident-owner@example.invalid")
        cls.other = users.create_superuser("incident-owner2@example.invalid")
        cls.roles = {}
        for role in ("support", "engineer", "moderator", "sales", "finance"):
            user = users.create_user(f"incident-{role}@example.invalid", is_staff=True)
            user.groups.add(Group.objects.get(name=PREFIX + role))
            cls.roles[role] = user
        cls.customer = users.create_user("incident-customer@example.invalid")
        tenant = Company(name="Synthetic tenant")
        with company_scope(tenant.pk):
            tenant.save()
            Membership.objects.create(company=tenant, user=cls.customer, role="owner")

    def setUp(self):
        self.owner_api = client_for(self.owner)

    def register(self, **changes):
        response = self.owner_api.post(INCIDENTS, SIGNAL | changes, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertFalse(response.data["result"]["replayed"])
        self.assertEqual(response["Cache-Control"], "private, no-store")
        self.assertNotIn(SIGNAL["reason"].encode(), response.content)
        return response.data["result"]["incident"]

    def test_internal_roles_mfa_revocation_and_no_tenant_authority(self):
        row = self.register()
        url = INCIDENTS + row["id"] + "/"
        command = {"status": "in_progress", "version": 1, "reason": "OPS-3456"}
        self.assertIn(client_for(self.owner, False).get(INCIDENTS).status_code, (401, 403))
        for role, user in self.roles.items():
            with self.subTest(role=role):
                staff = client_for(user)
                allowed = role in {"support", "engineer"}
                result = staff.get(INCIDENTS)
                self.assertEqual(result.status_code, 200 if allowed else 403)
                if allowed:
                    self.assertFalse(result.data["result"]["canManage"])
                    self.assertEqual(result.data["result"]["items"], [row])
                    self.assertNotIn(SIGNAL["reason"].encode(), result.content)
                caps = staff.get(BASE + "control/me/").data["result"]["capabilities"]
                self.assertEqual("incidents.inspect" in caps, allowed)
                self.assertNotIn("incidents.manage", caps)
                dashboard = staff.get(BASE + "control/dashboard/").data["result"]
                self.assertEqual("incidentCounters" in dashboard, allowed)
                self.assertEqual(staff.post(INCIDENTS, SIGNAL, format="json").status_code, 403)
                self.assertEqual(staff.patch(url, command, format="json").status_code, 403)
        tenant = client_for(self.customer)
        self.assertEqual(tenant.get(INCIDENTS).status_code, 403)
        self.assertEqual(tenant.post(INCIDENTS, SIGNAL, format="json").status_code, 403)
        self.assertEqual(tenant.patch(url, command, format="json").status_code, 403)
        engineer = client_for(self.roles["engineer"])
        self.assertEqual(engineer.get(INCIDENTS).status_code, 200)
        self.roles["engineer"].groups.remove(Group.objects.get(name=PREFIX + "engineer"))
        self.assertEqual(engineer.get(INCIDENTS).status_code, 403)
        self.assertEqual(PlatformIncident.objects.get().status, "open")
        self.assertEqual(PlatformOperationAudit.objects.filter(target_type="platform_incident").count(), 1)

    def test_lifecycle_idempotency_across_owners_and_audit(self):
        row = self.register()
        url = INCIDENTS + row["id"] + "/"
        self.assertEqual((row["status"], row["version"], row["resolvedAt"]), ("open", 1, None))
        other = client_for(self.other)
        for expected, current in ((1, row), (2, None), (3, None)):
            if expected > 1:
                status = "in_progress" if expected == 2 else "resolved"
                command = {"status": status, "reason": f"OPS-345{expected}", "version": expected - 1}
                moved = self.owner_api.patch(url, command, format="json")
                self.assertEqual(moved.status_code, 200, moved.data)
                current = moved.data["result"]
                self.assertEqual((current["status"], current["version"]), (status, expected))
                self.assertEqual(bool(current["resolvedAt"]), expected == 3)
                stale = other.patch(url, command, format="json")
                self.assertEqual((stale.status_code, stale.data["code"]), (409, "incident_conflict"))
            replay = other.post(INCIDENTS, SIGNAL, format="json")
            self.assertEqual(replay.status_code, 200)
            self.assertEqual(replay.data["result"], {"incident": current, "replayed": True})
        self.assertEqual(PlatformIncident.objects.count(), 1)
        events = PlatformOperationAudit.objects.filter(target_type="platform_incident", target_id=row["id"]).order_by("pk")
        self.assertEqual(list(events.values_list("action", "reason", "actor_id")), [
            ("incident.register", "OPS-9876", self.owner.pk),
            ("incident.in_progress", "OPS-3452", self.owner.pk),
            ("incident.resolved", "OPS-3453", self.owner.pk),
        ])
        self.assertEqual([event.metadata["version"] for event in events], [1, 2, 3])
        self.assertTrue(all(set(event.metadata) == {"component", "severity", "status", "version"} for event in events))

    def test_conflicts_do_not_overwrite_or_add_audit_records(self):
        row = self.register()
        for changes in ({"component": "api"}, {"severity": "low"}, {"reason": "OPS-1234"}):
            response = self.owner_api.post(INCIDENTS, SIGNAL | changes, format="json")
            self.assertEqual((response.status_code, response.data["code"]), (409, "incident_conflict"))
        uri = INCIDENTS + row["id"] + "/"
        for status, version in (("resolved", 1), ("in_progress", 2)):
            command = {"status": status, "reason": "OPS-3456", "version": version}
            self.assertEqual(self.owner_api.patch(uri, command, format="json").status_code, 409)
        self.assertEqual(self.owner_api.get(INCIDENTS).data["result"]["items"], [row])
        self.assertEqual(PlatformOperationAudit.objects.filter(target_type="platform_incident").count(), 1)

    def test_counters_filters_and_pagination_are_real(self):
        self.assertEqual(self.owner_api.get(INCIDENTS).data["result"]["counters"]["total"], 0)
        first = self.register()
        second = self.register(signalKey="INC-12346", component="api", severity="low")
        third = self.register(signalKey="OPS-12347")
        command = {"status": "in_progress", "version": 1, "reason": "OPS-3456"}
        for item in (first, second):
            self.assertEqual(self.owner_api.patch(INCIDENTS + item["id"] + "/", command, format="json").status_code, 200)
        self.assertEqual(self.owner_api.patch(INCIDENTS + first["id"] + "/",
                         command | {"status": "resolved", "version": 2}, format="json").status_code, 200)
        filtered = self.owner_api.get(INCIDENTS, {"severity": "high", "component": "worker", "limit": 1}).data["result"]
        self.assertTrue(filtered["canManage"])
        self.assertEqual((filtered["total"], filtered["nextOffset"], filtered["items"]), (2, 1, [third]))
        following = self.owner_api.get(INCIDENTS, {"severity": "high", "limit": 1, "offset": 1}).data["result"]
        self.assertIsNone(following["nextOffset"])
        self.assertEqual(following["items"][0]["id"], first["id"])
        active = self.owner_api.get(INCIDENTS, {"status": "in_progress"}).data["result"]
        self.assertEqual(active["items"][0]["id"], second["id"])
        dashboard = self.owner_api.get(BASE + "control/dashboard/").data["result"]
        for counters in (filtered["counters"], active["counters"], dashboard["incidentCounters"]):
            self.assertEqual(counters, {"open": 1, "inProgress": 1, "resolved": 1, "total": 3})

    def test_only_bounded_operational_signals_and_complete_commands_are_accepted(self):
        for changes in ({"signalKey": "abc"}, {"component": "other"}, {"severity": "unrated"},
                        {"reason": "short"}, {"reason": "synthetic@example.invalid"}, {"payload": "unexpected"}):
            self.assertEqual(self.owner_api.post(INCIDENTS, SIGNAL | changes, format="json").status_code, 400)
        self.assertFalse(PlatformIncident.objects.exists())
        self.assertFalse(PlatformOperationAudit.objects.filter(target_type="platform_incident").exists())
        self.assertEqual(self.owner_api.get(INCIDENTS, {"limit": 0}).status_code, 400)
        row = self.register()
        command = {"status": "in_progress", "version": 1, "reason": "OPS-3456"}
        for field in command:
            missing = {key: value for key, value in command.items() if key != field}
            self.assertEqual(self.owner_api.patch(INCIDENTS + row["id"] + "/", missing, format="json").status_code, 400)
        self.assertEqual(self.owner_api.patch(INCIDENTS + str(uuid4()) + "/", command, format="json").status_code, 404)
