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
