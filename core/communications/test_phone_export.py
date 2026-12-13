"""PRE-18.3-007: explicit bounded downloads of a live, owner-only call journal."""
from datetime import timedelta
import time
from unittest.mock import patch
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from core import models as m
from core.auth import issue_session
from core.middleware import set_tenant

from .models_phone import PhoneLeg
from .phone_views import EXPORT_CURSOR_TTL, journal_row


URL = "/api/v1/communications/phone/calls/export/"


class PhoneExportTests(TestCase):
    def setUp(self):
        self.company = m.Company.objects.create(name="Synthetic call history", status="active")
        self.other = m.Company.objects.create(name="Separate synthetic history", status="active")
        set_tenant(self.company.pk)
        self.owner, self.client = self.account("owner")
        self.staff, self.staff_client = self.account("staff")
        _, self.admin_client = self.account("admin")
        self.branch = m.Branch.objects.create(company=self.company, name="Synthetic branch")
        self.number = m.PhoneNumber.objects.create(company=self.company, branch=self.branch, e164="+12025550171")
        self.instant = timezone.now().replace(microsecond=246813) - timedelta(hours=1)
        self.filters = {"search":"Synthetic selection", "direction":"inbound", "branchId":str(self.branch.pk),
                        "disposition":"completed", "assigneeId":self.staff.pk}
        set_tenant(self.other.pk)
        m.Membership.objects.create(company=self.other, user=self.owner, role="owner")
        self.neighbor = m.Call.objects.create(company=self.other, caller="+12025550172", state="ended",
                                               started_at=self.instant, ended_at=self.instant)
        set_tenant(self.company.pk)

    def account(self, role):
        name = f"calls.{role}@example.invalid"
        user = get_user_model().objects.create_user(username=name, email=name)
        m.Membership.objects.create(company=self.company, user=user, role=role)
        client = APIClient(HTTP_AUTHORIZATION="Bearer " + issue_session(user, verified=True))
        return user, client

    def matching(self, size):
        set_tenant(self.company.pk)
        contact = m.Contact.objects.create(company=self.company, name=self.filters["search"])
        rows = [m.Call(company=self.company, number=self.number, contact=contact, caller="+12025550173",
                  assignee=self.staff, started_at=self.instant, ended_at=self.instant+timedelta(seconds=10),
                  state="ended", rating=1, flags=["Synthetic"]) for _ in range(size)]
        m.Call.objects.bulk_create(rows)
        PhoneLeg.objects.bulk_create([PhoneLeg(company=self.company, call=row, direction="inbound") for row in rows])
        return sorted((row.pk for row in rows), reverse=True)

    def fetch(self, params, *, company=None, client=None, expected=200):
        company = company or self.company
        response = (client or self.client).get(URL, params, HTTP_X_COMPANY_ID=str(company.pk))
        self.assertEqual(response.status_code, expected)
        if expected == 200:
            self.assertEqual(response["Content-Disposition"], "attachment; filename=phone-journal.json")
            self.assertEqual(response["Cache-Control"], "private, no-store")
        return response.json()

    def audit(self):
        set_tenant(self.company.pk)
        return list(m.Audit.objects.filter(company=self.company, action="phone.export")
                    .order_by("created_at", "pk").values_list("after", flat=True))

    def test_filtered_1001_equal_timestamps_and_unchanged_legacy_file(self):
        expected = self.matching(1001)
        for number, index in enumerate((0, 0, 1000), 1):
            m.Lead.objects.create(company=self.company, number=number, source="call", source_id=expected[index],
                                  type="other", title="Synthetic linked lead")
        reference = [journal_row(m.Call.objects.get(company=self.company, pk=expected[i])) for i in (0, 1, 1000)]
        # An additional newer row does not match the applied selection.
        m.Call.objects.create(company=self.company, caller="+12025550174", state="failed")
        legacy = self.fetch({**self.filters, "limit":25, "offset":25})
        self.assertEqual(set(legacy), {"records","maxRecords"})
        self.assertEqual(legacy["maxRecords"], 1000)
        self.assertEqual(len(legacy["records"]), 1000)
        with CaptureQueriesContext(connection) as queries:
            first = self.fetch({**self.filters, "paged":1})
        reads = [q["sql"] for q in queries if 'FROM "core_call"' in q["sql"]]
        self.assertEqual(len(reads), 1)
        self.assertIn("LIMIT 1001", reads[0])
        self.assertEqual(sum('FROM "core_lead"' in q["sql"] for q in queries), 1)
        self.assertLess(len(queries), 35)
        self.assertEqual(first["records"], legacy["records"])
        self.assertEqual((first["maxRecords"], first["count"], first["hasMore"]), (1000,1000,True))
        cursor = first["nextCursor"]
        self.assertTrue(0 < len(cursor) <= 512)
        self.assertNotIn(self.filters["search"], cursor)
        self.assertNotIn(str(expected[999]), cursor)
        self.assertNotIn("12025550173", cursor)
        last = self.fetch({**self.filters, "paged":1, "cursor":cursor, "limit":10, "offset":100})
        self.assertEqual((last["maxRecords"],last["count"],last["hasMore"],last["nextCursor"]), (1000,1,False,None))
        data = first["records"] + last["records"]
        self.assertEqual([data[i] for i in (0, 1, 1000)], reference)
        self.assertEqual([len(row["leadIds"]) for row in reference], [2, 0, 1])
        ids = [UUID(row["id"]) for row in data]
        self.assertEqual(ids, expected)
        self.assertEqual(len(set(ids)), 1001)
        self.assertNotIn(self.neighbor.pk, ids)
        self.assertTrue(all(row["companyId"] == str(self.company.pk) for row in data))
        self.assertEqual((data[-1]["rating"],data[-1]["flags"]), (1, ["Synthetic"]))
        self.assertEqual(self.audit(), [{"count":1000, "continuation":False}, {"count":1000, "continuation":False},
                                        {"count":1, "continuation":True}])

    def test_exact_page_and_no_matches_have_no_continuation(self):
        self.matching(1000)
        exact = self.fetch({"paged":1})
        self.assertEqual((exact["count"],exact["hasMore"],exact["nextCursor"]), (1000,False,None))
        self.assertEqual(self.fetch({"search":"absent", "paged":1}),
            {"records":[], "count":0, "maxRecords":1000, "hasMore":False, "nextCursor":None})
        self.assertEqual(self.fetch({"search":"absent"}), {"records":[], "maxRecords":1000})
        self.assertEqual(len(self.audit()), 3)

    def test_changing_filters_or_company_requires_an_explicit_new_page(self):
        self.matching(1001)
        first = self.fetch({**self.filters, "paged":1})
        token = first["nextCursor"]
        self.fetch({**self.filters, "cursor":token}, expected=400)
        request = {**self.filters, "paged":1, "cursor":token}
        for key, change in {"search":"different", "direction":"outbound", "branchId":None,
                            "disposition":"failed", "assigneeId":self.owner.pk}.items():
            with self.subTest(filter=key):
                modified = request.copy()
                if change is None:
                    modified.pop(key)
                else:
                    modified[key] = change
                self.fetch(modified, expected=400)
        self.fetch(request, company=self.other, expected=400)
        with patch("cryptography.fernet.time.time", return_value=time.time()+EXPORT_CURSOR_TTL+2):
            self.fetch(request, expected=400)
        self.assertEqual(len(self.audit()), 1)
        restarted = self.fetch({"search":"different", "paged":1})
        self.assertEqual(restarted["count"], 0)
        selected = self.fetch({"paged":1}, company=self.other)
        self.assertEqual([row["id"] for row in selected["records"]], [str(self.neighbor.pk)])
        self.assertEqual(len(self.audit()), 2)

    def test_newer_arrivals_do_not_shift_pages_and_mutable_filters_remain_live(self):
        expected = self.matching(1001)
        m.Call.objects.filter(company=self.company, pk=expected[-1]).update(
            started_at=self.instant - timedelta(minutes=1))
        first = self.fetch({"paged":1, "disposition":"completed"})
        # A newer matching record must not move the previous boundary.
        set_tenant(self.company.pk)
        m.Call.objects.create(company=self.company, caller="+12025550175", started_at=timezone.now(),
                              ended_at=timezone.now(), state="ended")
        params = {"paged":1, "disposition":"completed", "cursor":first["nextCursor"]}
        self.assertEqual([row["id"] for row in self.fetch(params)["records"]], [str(expected[-1])])
        set_tenant(self.company.pk)
        m.Call.objects.filter(company=self.company, pk=expected[-1]).update(transferred=True)
        self.assertEqual(self.fetch(params)["count"], 0)
        self.assertEqual(len(self.audit()), 3)

    def test_operational_roles_do_not_gain_export(self):
        for actor in (self.admin_client,self.staff_client):
            for params in ({}, {"paged":1}):
                self.fetch(params, client=actor, expected=403)
        self.assertEqual(self.audit(), [])
