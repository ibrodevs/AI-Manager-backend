from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from .auth import issue_session
from .models import Call, Company, Membership, PhoneNumber


@override_settings(SECURE_SSL_REDIRECT=False)
class NumberSetupTests(TestCase):
    def setUp(self):
        user = get_user_model()
        self.owner = user.objects.create_user(username="owner-number@test.local", password="test")
        self.admin = user.objects.create_user(username="admin-number@test.local", password="test")
        self.staff = user.objects.create_user(username="staff-number@test.local", password="test")
        self.accountant = user.objects.create_user(username="accountant-number@test.local", password="test")
        self.other = user.objects.create_user(username="other-number@test.local", password="test")
        self.company = Company.objects.create(name="First")
        self.foreign_company = Company.objects.create(name="Second")
        Membership.objects.create(company=self.company, user=self.owner, role="owner")
        self.admin_member = Membership.objects.create(company=self.company, user=self.admin, role="admin", permissions={})
        Membership.objects.create(company=self.company, user=self.staff, role="staff")
        Membership.objects.create(company=self.company, user=self.accountant, role="accountant")
        Membership.objects.create(company=self.foreign_company, user=self.other, role="owner")
        self.foreign = PhoneNumber.objects.create(company=self.foreign_company, e164="+996555000009")
        self.client = APIClient()

    def login(self, user):
        self.client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(user, True))

    def cmd(self, name, *args):
        return self.client.post(f"/api/v1/commands/{name}/", {"args": list(args)}, format="json")

    def numbers(self):
        return self.client.get("/api/v1/read/getNumbers/")

    def test_lifecycle_and_verified_only_after_inbound_event(self):
        self.login(self.owner)
        created = self.cmd("createNumber", {"e164": "+996555000001", "operator": "Operator"})
        self.assertEqual(created.status_code, 200)
        number_id = created.data["id"]
        self.assertEqual(created.data["connectionStatus"], "added")
        self.assertNotIn("trunkId", created.data)
        self.assertEqual(self.numbers().data[0]["operator"], "Operator")
        self.assertEqual(self.cmd("updateNumber", number_id, {"operator": "Other"}).status_code, 200)
        self.assertEqual(self.numbers().data[0]["operator"], "Other")
        self.assertEqual(self.cmd("updateNumber", number_id, {"trunkId": "fake"}).status_code, 400)
        self.assertEqual(self.cmd("createNumber", {"e164": "+996555000002", "trunkId": "fake"}).status_code, 400)
        number = PhoneNumber.objects.get(pk=number_id)
        number.trunk_id = "provisioned"
        number.save(update_fields=["trunk_id"])
        self.assertEqual(self.numbers().data[0]["connectionStatus"], "pending")
        self.assertIsNone(self.numbers().data[0]["forwardingCommand"])
        number.forwarding_destination = "+996555888888"
        number.forwarding_operator = "Other"
        number.forwarding_template = "*{destination}#"
        number.save(update_fields=["forwarding_destination", "forwarding_operator", "forwarding_template"])
        self.assertEqual(self.numbers().data[0]["forwardingCommand"], "*+996555888888#")
        self.assertEqual(self.cmd("updateNumber", number_id, {"forwardingTemplate": "fake"}).status_code, 400)
        self.cmd("updateNumber", number_id, {"operator": "Unverified"})
        self.assertIsNone(self.numbers().data[0]["forwardingCommand"])
        self.cmd("updateNumber", number_id, {"operator": "Other"})
        Call.objects.create(company=self.company, number=number, trunk_id="provisioned", state="received", caller="+996555123456")
        self.assertEqual(self.numbers().data[0]["connectionStatus"], "verified")
        self.assertEqual(self.cmd("deleteNumber", number_id).status_code, 400)
        other = self.cmd("createNumber", {"e164": "+996555000002"})
        self.assertEqual(self.cmd("deleteNumber", other.data["id"]).status_code, 200)
        self.assertFalse(PhoneNumber.objects.filter(pk=other.data["id"]).exists())

    def test_roles_tenant_and_no_partial_update(self):
        self.login(self.owner)
        own = self.cmd("createNumber", {"e164": "+996555000001"}).data["id"]
        for user in (self.staff, self.accountant, self.admin):
            self.login(user)
            self.assertEqual(self.cmd("createNumber", {"e164": "+996555000003"}).status_code, 403)
            self.assertEqual(self.cmd("updateNumber", own, {"operator": "bad"}).status_code, 403)
            self.assertEqual(self.cmd("deleteNumber", own).status_code, 403)
        self.admin_member.permissions = {"integrations": True}
        self.admin_member.save(update_fields=["permissions"])
        self.login(self.admin)
        self.assertEqual(self.cmd("updateNumber", own, {"operator": "Allowed"}).status_code, 200)
        self.assertEqual(self.cmd("updateNumber", own, {"operator": "partial", "trunkId": "bad"}).status_code, 400)
        self.assertEqual(PhoneNumber.objects.get(pk=own).operator, "Allowed")
        self.assertEqual(self.cmd("updateNumber", self.foreign.pk, {"operator": "bad"}).status_code, 404)
        self.assertEqual(self.cmd("deleteNumber", self.foreign.pk).status_code, 404)
        self.assertEqual(len(self.numbers().data), 1)
        self.login(self.other)
        self.assertEqual(self.cmd("updateNumber", own, {"operator": "bad"}).status_code, 404)
        self.assertEqual(len(self.numbers().data), 1)
