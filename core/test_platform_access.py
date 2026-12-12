from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient
from .auth import issue_session
from .platform_access import DEPARTMENTS, platform_roles


class PlatformAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        U = get_user_model()
        cls.owner = U.objects.create_superuser("platform-root@example.invalid", password="test-only-random-P3cf")
        cls.engineer = U.objects.create_user("engineer@example.invalid", is_staff=True)
        cls.client_user = U.objects.create_user("customer@example.invalid")

    @staticmethod
    def session(user, verified=True):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(user, verified))
        return client

    def test_departments_have_no_tenant_access_and_every_assignment_is_logged(self):
        client = self.session(self.owner)
        self.assertEqual(client.get("/api/v1/platform/me/").data, {"roles":["platform_owner"], "tenantAccessGranted":False})
        path = f"/api/v1/platform/staff/{self.engineer.pk}/departments/"
        self.assertEqual(client.put(path, {"roles":["support"]}, format="json").status_code, 400)
        for role in DEPARTMENTS:
            response = client.put(path, {"roles":[role],"reason":"OPS-1234"}, format="json")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.data, {"roles":[role], "tenantAccessGranted":False})
        self.assertEqual(self.session(self.engineer).get("/api/v1/platform/me/").data["roles"],["engineer"])
        self.assertEqual(self.session(self.engineer).get("/api/v1/leads/").status_code,404)
        self.assertEqual(LogEntry.objects.filter(user=self.owner, object_id=str(self.engineer.pk)).count(),5)
        self.assertEqual(client.put(path, {"roles":[],"reason":"OPS-1234"}, format="json").status_code,200)
        self.assertEqual(platform_roles(self.engineer),[])
        self.assertEqual(self.session(self.engineer).get("/api/v1/platform/me/").status_code,403)

    def test_only_verified_platform_owner_manages_departments_for_existing_staff(self):
        self.assertEqual(self.session(self.client_user).get("/api/v1/platform/me/").status_code,403)
        path = f"/api/v1/platform/staff/{self.engineer.pk}/departments/"
        self.assertIn(self.session(self.owner,False).put(path,{"roles":["support"],"reason":"OPS-1234"},format="json").status_code,[401,403])
        self.assertEqual(self.session(self.engineer).put(path,{"roles":["support"],"reason":"OPS-1234"},format="json").status_code,403)
        self.assertEqual(self.session(self.owner).put(path,{"roles":["platform_owner"],"reason":"OPS-1234"},format="json").status_code,400)
        p=f"/api/v1/platform/staff/{self.client_user.pk}/departments/"
        self.assertEqual(self.session(self.owner).put(p,{"roles":["support"],"reason":"OPS-1234"},format="json").status_code,404)

    def test_browser_admin_requires_company_selection_and_records_read(self):
        from django.test import Client
        from . import models as m
        from .platform5.access import company_scope
        company=m.Company(name="Synthetic unit")
        with company_scope(company.pk):
            company.save()
            m.Membership.objects.create(company=company,user=self.client_user,role="staff")
        client=Client(); client.force_login(self.owner)
        profile, _ = m.AccountProfile.objects.get_or_create(user=self.owner)
        session=client.session
        session["admin_mfa"]=True
        session["admin_session_epoch"]=profile.admin_session_epoch
        session.save()
        p="/admin/core/membership/"
        self.assertEqual(client.get(p).context["cl"].result_count,0)
        self.assertEqual(client.get(p,{"tenant":str(company.pk)}).context["cl"].result_count,0)
        expected = {"tenant":str(company.pk), "procedure":"OPS-1234"}
        self.assertEqual(client.get(p,expected).context["cl"].result_count,1)
        with company_scope(company.pk):
            self.assertEqual(m.Audit.objects.filter(company=company,action="platform.scope.read",
                entity="core.membership",detail="OPS-1234").count(),1)
