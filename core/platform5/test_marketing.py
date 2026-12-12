from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from core.auth import issue_session

from .access_models import PlatformOperationAudit
from .marketing_models import PublicRequest


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                                        "LOCATION": "stage5-marketing-unit"}})
class MarketingTest(TestCase):
    @classmethod
    def setUpTestData(cls):
        for role in ("sales", "engineer"):
            Group.objects.get_or_create(name="allmanager.platform." + role)

    def setUp(self):
        cache.clear()
        self.client = APIClient()
        self.payload = {"requestId": str(uuid4()), "source": "demo", "name": "Synthetic lead",
                        "companyName": "Example Team", "contactEmail": "lead@example.invalid",
                        "utm": {"utm_source": "synthetic", "utm_campaign": "stage5"}, "consent": True,
                        "noticeVersion": "isolated-synthetic-v1"}
        self.intake = reverse("public-marketing-intake")
        self.list = reverse("staff-marketing-requests")

    def authenticate(self, role, verified=True):
        user = get_user_model().objects.create_user(username=f"{role}-{uuid4()}", is_staff=role != "tenant",
                                                     is_superuser=role == "platform_owner")
        if role in ("sales", "engineer"):
            user.groups.add(Group.objects.get(name="allmanager.platform." + role))
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer " + issue_session(user, verified))
        return client

    @patch.dict("os.environ", {"MARKETING_REQUESTS_ENABLED": "0", "MARKETING_NOTICE_VERSION": "isolated-synthetic-v1"})
    def test_disabled_is_inert(self):
        self.assertEqual(self.client.get(self.intake).json(), {"enabled": False, "noticeVersion": ""})
        self.assertEqual(self.client.post(self.intake, self.payload, format="json").status_code, 503)
        self.assertFalse(PublicRequest.objects.exists())

    @patch.dict("os.environ", {"MARKETING_REQUESTS_ENABLED": "1", "MARKETING_NOTICE_VERSION": "isolated-synthetic-v1"})
    def test_validate_consent_and_bound_fields(self):
        for change in ({"consent": False}, {"noticeVersion": "older"}, {"source": "unmapped"},
                       {"utm": {"unexpected": "synthetic"}}, {"utm": {"utm_source": "x" * 181}},
                       {"contactEmail": "not-an-email"}, {"contactEmail": "reserved@example.org"}, {"name": ""}):
            self.assertEqual(self.client.post(self.intake, {**self.payload, **change}, format="json").status_code, 400)
        oversize = self.client.post(self.intake, {**self.payload, "name": "x" * 9000}, format="json")
        self.assertEqual(oversize.status_code, 413)
        self.assertFalse(PublicRequest.objects.exists())

    @patch.dict("os.environ", {"MARKETING_REQUESTS_ENABLED": "1", "MARKETING_NOTICE_VERSION": "isolated-synthetic-v1"})
    def test_intake_saved_once_and_only_confirmed_sales_or_owner_can_reload(self):
        self.assertTrue(self.client.get(self.intake).json()["enabled"])
        first = self.client.post(self.intake, self.payload, format="json")
        self.assertEqual(first.status_code, 202)
        self.assertEqual(first.json(), {"status": "saved"})
        self.assertEqual(self.client.post(self.intake, self.payload, format="json").status_code, 202)
        self.assertEqual(PublicRequest.objects.count(), 1)
        self.assertEqual(PublicRequest.objects.get().consent_version, "isolated-synthetic-v1")
        self.assertIn(self.client.get(self.list).status_code, (401, 403))
        for client in (self.authenticate("tenant"), self.authenticate("engineer")):
            self.assertEqual(client.get(self.list).status_code, 403)
        self.assertEqual(self.authenticate("sales", verified=False).get(self.list).status_code, 401)
        for role in ("sales", "platform_owner"):
            response = self.authenticate(role).get(self.list)
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response["Cache-Control"])
            (entry,) = response.json()["results"]
            self.assertEqual((entry["source"], entry["kind"], entry["contactEmail"], entry["utm"]),
                             ("demo", "demo", self.payload["contactEmail"], self.payload["utm"]))
        self.assertEqual(PlatformOperationAudit.objects.filter(action="marketing.requests.read", metadata={}).count(), 2)
        sales_client = self.authenticate("sales")
        actor = get_user_model().objects.filter(groups__name="allmanager.platform.sales").order_by("id").last()
        actor.groups.clear()
        self.assertEqual(sales_client.get(self.list).status_code, 403)

    @patch.dict("os.environ", {"MARKETING_REQUESTS_ENABLED": "1", "MARKETING_NOTICE_VERSION": "isolated-synthetic-v1"})
    def test_cursor_exposes_not_more_than_one_page(self):
        PublicRequest.objects.bulk_create([PublicRequest(kind="sales", source="home", name="Synthetic",
                                           contact_email="lead@example.invalid", consent_version="isolated-synthetic-v1")
                                           for _ in range(42)])
        sales = self.authenticate("sales")
        page_1 = sales.get(self.list).json()
        self.assertEqual(len(page_1["results"]), 40)
        page_2 = sales.get(self.list, {"cursor": page_1["nextCursor"]}).json()
        self.assertEqual(len(page_2["results"]), 2)
        self.assertIsNone(page_2["nextCursor"])
        self.assertFalse({row["id"] for row in page_1["results"]} & {row["id"] for row in page_2["results"]})
