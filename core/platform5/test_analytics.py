import csv
from io import BytesIO, StringIO
from xml.etree import ElementTree
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from core import models as m
from core.auth import issue_session
from core.platform5.analytics import UNAVAILABLE
from core.platform5.analytics_exports import export_rows, safe_csv_cell
from core.platform5.analytics_fixture import DAY, seed_analytics

PATH="/api/v1/platform-management/analytics/"


def metric(report, group, key):
    section=next(s for s in report["sections"] if s["key"]==group)
    return next(r for r in section["rows"] if r["key"]==key)["value"]


def parse_xlsx(blob):
    with ZipFile(BytesIO(blob)) as z:
        root=ElementTree.fromstring(z.read("xl/worksheets/sheet1.xml"))
        ns={"x":"http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
        return [[("".join(cell.itertext())) for cell in row] for row in root.findall("x:sheetData/x:row",ns)]


class AnalyticsReportTests(TestCase):
    def setUp(self):
        self.co=m.Company.objects.create(name="Synthetic analytics",sphere="polyclinic",timezone="Asia/Bishkek")
        self.neighbor=m.Company.objects.create(name="Synthetic separate company",sphere="service")
        self.viewer,self.one,self.two,self.other=[get_user_model().objects.create_user(username=f"{name}@example.invalid",first_name=name)
                                                  for name in ("Viewer","North employee","South employee","Separate viewer")]
        self.viewer_member=m.Membership.objects.create(company=self.co,user=self.viewer,role="admin")
        self.one_member=m.Membership.objects.create(company=self.co,user=self.one,role="staff")
        self.two_member=m.Membership.objects.create(company=self.co,user=self.two,role="staff")
        m.Membership.objects.create(company=self.neighbor,user=self.other,role="admin")
        self.fixture=seed_analytics(self.co,self.one,self.two)
        self.query={"from":DAY,"to":DAY}
        self.desk=self.session(self.co,self.viewer)

    def session(self,company,user):
        c=APIClient()
        c.credentials(HTTP_AUTHORIZATION="Bearer "+issue_session(user),HTTP_X_COMPANY_ID=str(company.pk))
        return c

    def report(self,extra=None):
        response=self.desk.get(PATH,{**self.query,**(extra or {})})
        self.assertEqual(response.status_code,200,response.data)
        return response.json()

    def test_saved_cohorts_and_midnight(self):
        totals=self.report()
        for group,key,n in (
            ("calls","total",3),("calls","incoming",2),("calls","outgoing",1),("calls","answered",2),
            ("calls","missed",1),("calls","transfers",1),("calls","average",90),("leads","total",4),
            ("leads","converted",2),("leads","conversion",40),("leads","average",600),("leads","overdue",1),
            ("chats","total",2),("chats","closed",1),("chats","first_response",300),("chats","unread",3),
            ("bookings","appointments",4),("clinic","0",1),("clinic","1",1),("clinic","4",1),
            ("lead_status","new",1),("lead_status","in_progress",1),("lead_status","waiting",1),("lead_status","won",1),
            ("lead_sources","manual",2),("lead_sources","call",1),("lead_sources","chat",1),
            ("chat_channels","telegram",1),("chat_channels","widget",1),
        ):
            self.assertEqual(metric(totals,group,key),n,(group,key))
        self.assertEqual(metric(totals,"calls","peak"),"10:00")
        reasons={row["label"]:row["value"] for group in totals["sections"] if group["key"]=="reasons" for row in group["rows"]}
        self.assertEqual(reasons,{"Абонент завершил":1,"Без ответа линии":1,"Звонок завершён":1})
        self.assertEqual(totals["trend"],[{"day":DAY,"calls":3,"leads":4,"chats":2}])
        for key in ("quality","delivery","revenue","occupancy"):
            self.assertIsNone(metric(totals,"external",key))
        self.assertEqual(totals["timezone"],"Asia/Bishkek")
        tomorrow=self.report({"from":"2024-11-07","to":"2024-11-07"})
        self.assertEqual(metric(tomorrow,"calls","total"),1)
        self.assertIsNone(metric(tomorrow,"calls","incoming"))

    def test_branch_employee_filters_and_attribution(self):
        north=str(self.fixture["north"].pk)
        report=self.report({"branch":north})
        self.assertEqual(metric(report,"calls","total"),2)
        self.assertEqual(metric(report,"leads","total"),3)
        self.assertEqual(metric(report,"chats","total"),1)
        self.assertEqual(metric(report,"leads","conversion"),66.7)
        self.assertEqual(metric(report,"bookings","appointments"),3)
        self.assertEqual(metric(report,"bookings","unknown"),2)
        actor="employee:"+str(self.one_member.pk)
        self.assertEqual(metric(report,actor,"response"),300)
        self.assertEqual(metric(report,actor,"activity"),2)
        self.assertEqual(metric(report,actor,"handled"),3)
        self.assertEqual(metric(report,actor,"load"),2)
        self.assertEqual(metric(report,actor,"bookings"),1)
        narrowed=self.report({"branch":north,"employee":str(self.one_member.pk)})
        self.assertEqual(metric(narrowed,"calls","total"),2)
        self.assertEqual(metric(narrowed,"bookings","appointments"),1)
        self.assertIsNone(metric(narrowed,"clinic","0"))
        empty=self.report({"branch":north,"employee":str(self.two_member.pk)})
        self.assertEqual(metric(empty,"calls","total"),0)
        self.assertEqual(metric(empty,"leads","total"),0)

    def test_exports_are_same_report_and_keep_real_sample_evidence(self):
        query={**self.query,"branch":str(self.fixture["north"].pk),"employee":str(self.one_member.pk)}
        expected=[[str(cell) for cell in row] for row in export_rows(self.report(query))]
        csv_response=self.desk.get(PATH+"export/",{**query,"fileType":"csv"})
        self.assertEqual(csv_response.status_code,200)
        self.assertEqual(csv_response.headers["Cache-Control"],"private, no-store")
        rows=list(csv.reader(StringIO(csv_response.content.decode("utf-8-sig"))))
        self.assertEqual(rows,expected)
        book=self.desk.get(PATH+"export/",{**query,"fileType":"xlsx"})
        self.assertEqual(book.status_code,200)
        self.assertEqual(parse_xlsx(book.content),expected)
        for response in (csv_response,book):
            self.assertIn("attachment",response.headers["Content-Disposition"])
        self.assertIn(UNAVAILABLE,csv_response.content.decode("utf-8-sig"))
        self.assertNotIn("+12025550152",csv_response.content.decode("utf-8-sig"))
        self.assertEqual(m.Audit.objects.filter(company=self.co,action="analytics.export").count(),2)
        self.assertEqual(safe_csv_cell("=SUM(1,2)"),"'=SUM(1,2)")
        self.assertEqual(safe_csv_cell(-1),-1)

    def test_report_and_export_are_not_staff_or_cross_tenant_access_paths(self):
        non_manager=self.session(self.co,self.one)
        self.assertEqual(non_manager.get(PATH,self.query).status_code,403)
        self.assertEqual(non_manager.get(PATH+"export/",{**self.query,"fileType":"csv"}).status_code,403)
        other=self.session(self.neighbor,self.other)
        self.assertEqual(metric(other.get(PATH,self.query).json(),"calls","total"),0)
        self.assertEqual(other.get(PATH,{**self.query,"branch":str(self.fixture["north"].pk)}).status_code,404)
        self.assertEqual(other.get(PATH+"export/",{**self.query,"fileType":"xlsx","employee":str(self.one_member.pk)}).status_code,404)
        self.assertEqual(self.desk.get(PATH,{"from":"2021-01-01","to":DAY}).status_code,400)

    def test_seven_crm_stages_use_company_labels_kanban_filters_and_exported_values(self):
        crm = "/api/v1/business/crm/"
        owner = get_user_model().objects.create_user("report-owner@example.invalid")
        m.Membership.objects.create(company=self.co, user=owner, role="owner")
        api = APIClient(HTTP_AUTHORIZATION="Bearer " + issue_session(owner, True), HTTP_X_COMPANY_ID=str(self.co.pk))
        labels = {"scheduled": "Назначен приём", "completed": "Работа выполнена"}
        config = api.patch(crm + "statuses/", {"labels": labels}, format="json")
        self.assertEqual(config.status_code, 200, config.data)
        # The fixture contains four legacy leads without separate workflow rows.
        # Add the remaining stages using actual CRM transitions.
        cohort_time = m.Lead.objects.filter(company=self.co, number=1).get().created_at
        for number, code in enumerate(("scheduled", "completed", "cancelled"), 5):
            lead = m.Lead.objects.create(
                company=self.co, number=number, type="other", title="Synthetic confidential lead",
                branch=self.fixture["south"], assignee=self.two, created_at=cohort_time,
            )
            saved = api.patch(f"{crm}leads/{lead.pk}/", {"status": code}, format="json")
            self.assertEqual(saved.status_code, 200, saved.data)
            self.assertEqual(saved.data["status"], code)
        report = self.report()
        stages = next((s for s in report["sections"] if s["key"] == "lead_stage"), None)
        self.assertIsNotNone(stages)
        codes = ["new", "in_progress", "awaiting_reply", "scheduled", "completed", "cancelled", "closed"]
        self.assertEqual([r["key"] for r in stages["rows"]], codes)
        for row in stages["rows"]:
            kanban = self.desk.get(crm + "leads/", {"status": row["key"]})
            self.assertEqual(kanban.status_code, 200, kanban.data)
            self.assertEqual((row["label"], row["value"]), (config.data["labels"][row["key"]], 1))
            self.assertEqual(row["value"], kanban.data["count"])
        self.assertEqual(sum(r["value"] for r in stages["rows"]), metric(report, "leads", "total"))
        self.assertEqual(metric(report, "lead_status", "won"), 2)
        self.assertEqual(metric(report, "lead_status", "in_progress"), 2)
        self.assertNotIn("Synthetic confidential lead", str(report))
        expected = [[str(cell) for cell in row] for row in export_rows(report)]
        for fmt in ("csv", "xlsx"):
            response = api.get(PATH + "export/", {**self.query, "fileType": fmt})
            self.assertEqual(response.status_code, 200)
            rows = (list(csv.reader(StringIO(response.content.decode("utf-8-sig"))))
                    if fmt == "csv" else parse_xlsx(response.content))
            self.assertEqual(rows, expected)
            self.assertIn([stages["label"], labels["scheduled"], "1", "шт.", ""], rows)
        selected = self.report({"branch": str(self.fixture["south"].pk), "employee": str(self.two_member.pk)})
        self.assertEqual([metric(selected, "lead_stage", code) for code in codes], [1, 0, 0, 1, 1, 1, 0])
        separate = self.session(self.neighbor, self.other).get(PATH, self.query).json()
        self.assertNotIn(labels["scheduled"], str(separate))
        self.assertEqual([metric(separate, "lead_stage", code) for code in codes], [0] * 7)

    def test_same_legacy_value_does_not_collapse_crm_changes_in_the_selected_cohort(self):
        crm = "/api/v1/business/crm/leads/"
        lead = m.Lead.objects.get(company=self.co, number=3)
        for stage in ("scheduled", "in_progress", "scheduled"):
            response = self.desk.patch(f"{crm}{lead.pk}/", {"status": stage}, format="json")
            self.assertEqual(response.status_code, 200, response.data)
            report = self.report()
            self.assertEqual(metric(report, "lead_status", "in_progress"), 1)
            self.assertEqual(metric(report, "lead_stage", "scheduled"), int(stage == "scheduled"))
            self.assertEqual(metric(report, "lead_stage", "in_progress"), int(stage == "in_progress"))
        updated = self.desk.post("/api/v1/commands/updateLead/",
                                 {"args": [str(lead.pk), {"status": "waiting"}]}, format="json")
        self.assertEqual(updated.status_code, 200, updated.data)
        report = self.report()
        self.assertEqual(metric(report, "lead_stage", "scheduled"), 0)
        self.assertEqual(metric(report, "lead_stage", "awaiting_reply"), 2)
        self.assertEqual(metric(report, "lead_status", "waiting"), 2)
        tomorrow = self.report({"from": "2024-11-07", "to": "2024-11-07"})
        self.assertEqual(metric(tomorrow, "lead_stage", "awaiting_reply"), 0)
