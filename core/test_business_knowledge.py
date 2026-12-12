import io
import json
from zipfile import ZipFile

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .business_knowledge_models import KnowledgeEntry
from .knowledge_extract import extract

BASE="/api/v1/business/knowledge/"


def zipped(name,data):
    out=io.BytesIO()
    with ZipFile(out,"w") as f: f.writestr(name,data)
    return out.getvalue()


def pdf_example():
    stream=b"BT /F1 12 Tf 10 10 Td (Local documentation) Tj ET"
    return _pdf([
       b"<< /Type /Catalog /Pages 2 0 R >>",
       b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
       b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 200 200] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
       b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
       b"<< /Length %d >>\nstream\n"%len(stream)+stream+b"\nendstream",
    ])


def _pdf(objects):
    data=b"%PDF-1.4\n"
    offsets=[]
    for index,obj in enumerate(objects,1):
        offsets.append(len(data))
        data+=b"%d 0 obj\n"%index+obj+b"\nendobj\n"
    tail=b"xref\n0 %d\n0000000000 65535 f \n"%(len(offsets)+1)
    tail+=b"".join(b"%010d 00000 n \n"%n for n in offsets)
    return data+tail+b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n"%(len(offsets)+1,len(data))


class BusinessKnowledgeTests(TestCase):
    def setUp(self):
        self.owner=get_user_model().objects.create_user("writer@example.invalid",password="local-test-only")
        self.other=get_user_model().objects.create_user("elsewhere@example.invalid",password="local-test-only")
        self.company=m.Company.objects.create(name="Синтетическая мастерская",sphere="autoservice")
        foreign=m.Company.objects.create(name="Другой синтетический филиал")
        m.Membership.objects.create(company=self.company,user=self.owner,role="owner")
        m.Membership.objects.create(company=foreign,user=self.other,role="owner")
        self.client=APIClient()
        self.client.credentials(HTTP_AUTHORIZATION="Bearer "+issue_session(self.owner,True))
        self.foreign=APIClient()
        self.foreign.credentials(HTTP_AUTHORIZATION="Bearer "+issue_session(self.other,True))

    def complete(self):
        values={"company.name":"Мастерская","company.name_stress":"мАстерская","company.description":"Сервис", "company.sphere":"autoservice",
                "branch.address":"Тестовый адрес", "branch.hours":{"mon":[["09:00","17:00"]]},"branch.phones":["+996555900123"],
                "payment.methods":["Карта"], "stop.never_promise":["Точная дата"],"stop.topics":["Приватные данные"],"stop.reply":"Спрошу сотрудника",
                "handoff.who":"Сотруднику","handoff.when":"По запросу","handoff.how":"callback","handoff.no_answer":"Создадим заявку",
                "style.greeting":"Здравствуйте!","style.languages":["ru"],"client.required":["Имя"]}
        m.Service.objects.create(company=self.company,name="Синтетическая услуга",price_type="exact",price_min=1000)
        for i in range(10):
            m.Faq.objects.create(company=self.company,question=f"Вопрос {i}",short_answer=f"Ответ {i}",long_answer=f"Подробный ответ {i}")
        self.assertEqual(self.client.post(BASE+"questionnaire/",{"fields":values},format="json").status_code,200)

    def publish(self):
        r=self.client.post("/api/v1/commands/publishQuestionnaire/",{"args":[]},format="json")
        self.assertEqual(r.status_code,200,r.data)
        return r.data

    def test_draft_and_explicit_permission_are_separate_from_published_snapshot(self):
        self.complete()
        url=BASE+"entries/"
        shared=self.client.post(url,{"title":"Разрешённое расписание","body":"Только после публикации","kind":"schedule","assistantAllowed":True,"category":"Справка","tags":["график"]},format="json")
        self.assertEqual(shared.status_code,201,shared.data)
        self.client.post(url,{"title":"Закрытый черновик","body":"Не публикуется","kind":"document"},format="json")
        self.assertEqual(self.client.get(BASE+"published/").status_code,404)
        self.assertEqual(len(self.client.get(url+"?kind=schedule&tag=график&category=Справка&q=разрешённое").data["items"]),1)
        version=self.publish()
        pub=self.client.get(BASE+"published/").data
        self.assertEqual(pub["version"],version)
        self.assertEqual(len(pub["knowledge"]["entries"]),1)
        self.assertEqual(pub["knowledge"]["fragments"][0]["sourceId"],shared.data["id"])
        self.assertNotIn("Закрытый черновик",json.dumps(pub,ensure_ascii=False,default=str))
        edit_url=url+shared.data["id"]+"/"
        self.assertEqual(self.client.patch(edit_url,{"title":"Новый вариант"},format="json").status_code,200)
        self.assertEqual(self.client.get(BASE+"published/").data["knowledge"]["entries"][0]["title"],"Разрешённое расписание")
        self.assertEqual(self.client.get(BASE+f"compare/{version}/").data["entries"][0]["state"],"changed")
        self.assertEqual(self.foreign.get(BASE+"published/").status_code,404)
        self.assertEqual(self.foreign.patch(edit_url,{"title":"Дополнительный текст"},format="json").status_code,404)
        self.assertEqual(self.client.get(BASE+"history/").status_code,200)

    def test_questionnaire_rules_and_non_applicability(self):
        self.complete()
        r=self.client.get("/api/v1/read/getQuestionnaire/")
        self.assertEqual(len(r.data["blockProgress"]),15)
        self.assertFalse(r.data["missingRequired"])
        url=BASE+"questionnaire/applicability/"
        self.assertEqual(self.client.post(url,{"field":"company.name","notApplicable":True,"reason":"нет"},format="json").status_code,400)
        edited=self.client.post(url,{"field":"promo.discounts","notApplicable":True,"reason":"Скидок нет"},format="json")
        self.assertEqual(edited.status_code,200,edited.data)
        self.assertEqual(self.client.get(BASE+"questionnaire/").data["notApplicable"]["promo.discounts"],"Скидок нет")
        invalid=self.client.post(BASE+"questionnaire/",{"fields":{"branch.hours":{"mon":[["09:00","17:00"],["11:00","15:00"]]}}},format="json")
        self.assertEqual(invalid.status_code,400)
        self.assertEqual(self.client.get(BASE+"questionnaire/").data["fields"]["branch.hours"],{"mon":[["09:00","17:00"]]})
        conditional=self.client.post(BASE+"questionnaire/",{"fields":{"promo.text":"Условия акции","client.never":["Имя"]}},format="json")
        self.assertIn("promo.dates",conditional.data["missingRequired"])
        self.assertTrue(conditional.data["contradictions"])

    def test_upload_preview_mask_and_manual_columns(self):
        preview=self.client.post(BASE+"documents/preview/",{"file":SimpleUploadedFile("test.txt","Офис открыт по субботам".encode())})
        self.assertEqual(preview.status_code,200,preview.data)
        self.assertIn("субботам",preview.data["text"])
        self.assertFalse(KnowledgeEntry.objects.exists())
        uploaded=self.client.post(BASE+"documents/upload/",{"file":SimpleUploadedFile("test.txt",b"example@example.invalid"),"kind":"dialogue"})
        self.assertEqual(uploaded.status_code,201,uploaded.data)
        self.assertNotIn("example.invalid",uploaded.data["body"])
        data="Цена;Длительность;Услуга\n12,50;30;Синтетический осмотр\n".encode()
        result=self.client.post(BASE+"services/import/",{"file":SimpleUploadedFile("table.csv",data),"name":2,"price":0,"duration":1})
        self.assertEqual(result.status_code,201,result.data)
        self.assertEqual(m.Service.objects.get().price_min,1250)

    def test_promotion_windows_and_staff_transfer_published_scope(self):
        from datetime import date
        from unittest.mock import patch
        self.complete()
        staff=m.Staff.objects.create(company=self.company,name="Синтетический сотрудник",hours={"mon":[["09:00","17:00"]]})
        transfer=BASE+f"staff/{staff.pk}/transfer/"
        value={"enabled":True,"phone":"+996555900123","hours":{"thu":[["11:00","13:00"]]}}
        self.assertEqual(self.foreign.put(transfer,value,format="json").status_code,404)
        self.assertEqual(self.client.put(transfer,{"enabled":True,"phone":"+996555900123"},format="json").status_code,400)
        self.assertEqual(self.client.put(transfer,{**value,"hours":{"thu":[["11:00","13:00"],["12:00","14:00"]]}},format="json").status_code,400)
        self.assertEqual(self.client.put(transfer,value,format="json").data,value)
        self.assertEqual(self.client.get("/api/v1/read/getQuestionnaire/").data["staffTransfer"][str(staff.pk)],value)
        staff.refresh_from_db()
        self.assertEqual(staff.hours,{"mon":[["09:00","17:00"]]})
        doc={"kind":"promotion","title":"Тестовая акция","body":"Только в даты","assistantAllowed":True}
        self.assertEqual(self.client.post(BASE+"entries/",doc,format="json").status_code,400)
        self.assertEqual(self.client.post(BASE+"entries/",{**doc,"promotionPeriod":"2026-02-30 — 2026-03-02"},format="json").status_code,400)
        self.assertEqual(self.client.post(BASE+"entries/",{**doc,"promotionPeriod":"2026-03-02 — 2026-02-28"},format="json").status_code,400)
        result=self.client.post(BASE+"entries/",{**doc,"promotionPeriod":"2026-02-01 — 2026-03-02"},format="json")
        self.assertEqual(result.status_code,201,result.data)
        self.assertEqual(self.client.post(BASE+"questionnaire/",{"fields":{"promo.text":"Срок ограничен","promo.dates":"в феврале"}},format="json").status_code,400)
        self.assertEqual(self.client.post(BASE+"questionnaire/",{"fields":{"promo.text":"Срок ограничен","promo.dates":"2026-02-01 — 2026-03-02"}},format="json").status_code,200)
        self.publish()
        with patch("core.business_knowledge.company_date",return_value=date(2026,2,20)):
            public=self.client.get(BASE+"published/").data
            self.assertEqual(public["fields"]["promo.text"],"Срок ограничен")
            self.assertEqual(public["knowledge"]["entries"][0]["id"],result.data["id"])
            self.assertEqual(public["staffTransfer"][0]["hours"],value["hours"])
        for absent in (date(2026,1,31),date(2026,3,3)):
            with patch("core.business_knowledge.company_date",return_value=absent):
                public=self.client.get(BASE+"published/").data
                self.assertNotIn("promo.text",public["fields"])
                self.assertEqual(public["knowledge"],{"entries":[],"fragments":[]})
        self.assertEqual(self.client.put(transfer,{"enabled":False},format="json").data,{"enabled":False})
        self.assertEqual(self.client.get(BASE+"published/").data["staffTransfer"][0]["phone"],value["phone"])
        self.publish()
        self.assertEqual(self.client.get(BASE+"published/").data["staffTransfer"],[])

    def test_pdf_docx_xlsx_offline_parsers(self):
        docx=zipped("word/document.xml",b'<w:document xmlns:w="urn:word"><w:body><w:p><w:r><w:t>Local documentation</w:t></w:r></w:p></w:body></w:document>')
        xlsx=zipped("xl/worksheets/sheet1.xml",b'<worksheet><sheetData><row><c r="A1" t="inlineStr"><is><t>Title</t></is></c><c r="B1" t="inlineStr"><is><t>Price</t></is></c></row><row><c r="A2" t="inlineStr"><is><t>Entry</t></is></c><c r="B2"><v>23</v></c></row></sheetData></worksheet>')
        for filename,data,text in [("test.docx",docx,"Local documentation"),("test.xlsx",xlsx,"Entry"),("test.pdf",pdf_example(),"Local documentation")]:
            with self.subTest(filename=filename):
                self.assertIn(text,extract(SimpleUploadedFile(filename,data))["text"])
