from django.contrib.auth import get_user_model
from types import SimpleNamespace
from django.core.cache import cache
from django.test import TestCase
from rest_framework.test import APIClient

from . import models as m, services as s
from .auth import issue_session
from .business_onboarding_models import AssistantConfigurationVersion, BusinessOnboarding
from .middleware import set_tenant


URL = "/api/v1/business/onboarding/"
HOURS = {"mon":[{"start":"09:00","end":"18:00"}]}
CONFIG = {"name":"Локальный помощник","primaryLanguage":"ru","additionalLanguages":["ky"],"voice":"warm",
    "tone":"formal","greeting":"Сообщение","answerStyle":"Кратко","rules":"Не обещать цену",
    "hours":HOURS,"stopTopics":["Оплата онлайн"],"complaintRules":"Записать жалобу",
    "handoffRules":"Передать оператору","endingRules":"Поблагодарить","mode":"off"}


class BusinessOnboardingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.company = m.Company.objects.create(name="Тестовая организация")
        self.owner = self.create_user("owner", self.company, "owner")
        self.client = self.client_for(self.owner, self.company)

    def tearDown(self):
        cache.clear()

    def create_user(self,label,company,role):
        user = get_user_model().objects.create_user(f"{label}@example.invalid",email=f"{label}@example.invalid")
        set_tenant(company.pk)
        m.Membership.objects.create(company=company,user=user,role=role)
        return user

    def client_for(self,user,company,verified=True):
        client=APIClient()
        client.credentials(HTTP_AUTHORIZATION="Bearer "+issue_session(user,verified=verified),HTTP_X_COMPANY_ID=str(company.pk))
        return client

    def patch(self,step,revision,**values):
        return self.client.patch(URL,{"step":step,"revision":revision,**values},format="json")

    def test_saves_progress_and_actual_company_fields(self):
        state=self.client.get(URL).data
        self.assertEqual(len(state["steps"]),12)
        self.assertIn("Рабочий телефон или email компании", [x["label"] for x in state["steps"][0]["missing"]])
        saved=self.patch(2,0,company={"name":"Офлайн","timezone":"Asia/Bishkek","country":"kg","contactEmail":"test@example.invalid"})
        self.assertEqual(saved.status_code,200,saved.data)
        self.assertEqual(saved.data["company"]["country"],"KG")
        self.assertTrue(saved.data["steps"][0]["complete"])
        self.assertEqual(self.patch(3,0).status_code,409)
        self.assertEqual(self.patch(3,1,company={"sphere":"polyclinic"}).data["template"]["sections"][0],"Врачи и специальности")
        self.assertEqual(self.patch(2,2).status_code,200)
        restarted=self.client_for(self.owner,self.company).get(URL).data
        self.assertEqual(restarted["currentStep"],2)
        self.assertEqual(restarted["company"]["name"],"Офлайн")

    def test_assistant_validates_and_versions_all_settings_without_activating_ai(self):
        denied=self.patch(9,0,assistant={**CONFIG,"additionalLanguages":["ru"]})
        self.assertEqual(denied.status_code,400,denied.data)
        first=self.patch(9,0,assistant=CONFIG)
        self.assertEqual(first.status_code,200,first.data)
        self.assertEqual(first.data["assistant"]["configuration"],CONFIG)
        second=self.patch(9,1,assistant={**CONFIG,"mode":"consultation"})
        third=self.patch(9,2,assistant={**CONFIG,"mode":"consultation"})
        self.assertEqual(second.data["assistant"]["version"],2)
        self.assertIn("assistant.greeting", [x["key"] for x in second.data["steps"][8]["missing"]])
        self.assertEqual(third.data["assistant"]["version"],2)
        self.assertEqual(third.data["actualAiStatus"],"not_connected")
        self.company.refresh_from_db()
        self.assertEqual(self.company.ai_mode,"off")
        history=self.client.get(URL+"assistant/versions/").data
        self.assertEqual([v["configuration"]["mode"] for v in history],["consultation","off"])

    def test_member_cannot_read_or_write_and_other_company_not_visible(self):
        staff=self.create_user("staff",self.company,"staff")
        self.assertEqual(self.client_for(staff,self.company).get(URL).status_code,403)
        self.assertEqual(self.client_for(staff,self.company).patch(URL,{"step":2,"revision":0},format="json").status_code,403)
        other=m.Company.objects.create(name="Другая")
        self.assertEqual(self.client_for(self.owner,other).get(URL).status_code,404)
        self.assertEqual(self.client_for(self.owner,other).post(URL+"submit/",{"revision":0},format="json").status_code,404)
        set_tenant(self.company.pk)
        self.assertFalse(BusinessOnboarding.objects.filter(company=self.company).exists())

    def test_submission_enforces_real_data_and_creates_one_queued_review_without_outbound(self):
        refused=self.client.post(URL+"submit/",{"revision":0},format="json")
        self.assertEqual(refused.status_code,400,refused.data)
        self.assertIn("3",refused.data["fields"]["steps"])
        self.assertIn("8",refused.data["fields"]["steps"])
        self.company.country="KG"
        self.company.contact_phone="+996555000031"
        self.company.hours=HOURS
        self.company.save()
        set_tenant(self.company.pk)
        m.Branch.objects.create(company=self.company,name="Основной",address="Вымышленный адрес",hours=HOURS)
        m.Service.objects.create(company=self.company,name="Тестовая услуга",price_type="exact",price_min=200)
        m.Staff.objects.create(company=self.company,name="Специалист")
        from .business_knowledge import scope_fields, is_required
        kinds = {"text":"Тестовые данные", "textarea":"Подтверждённые правила", "select":"other",
                 "list":["Тестовый пункт"], "hours":HOURS,"phones":["+996555000031"]}
        fields = {f["key"]:kinds[f["kind"]] for b in s.BLOCKS for f in scope_fields(b,{},self.company.sphere)
                  if is_required(f,{},"leads")}
        fields["company.sphere"] = self.company.sphere
        fields["style.languages"] = ["ru"]
        for n in range(10):
            m.Faq.objects.create(company=self.company,question=f"Вопрос {n}",short_answer=f"Ответ {n}")
        m.Questionnaire.objects.create(company=self.company, version=1, fields=fields)
        ctx=SimpleNamespace(company=self.company,member=m.Membership.objects.get(company=self.company,user=self.owner),
                            user=self.owner,META={})
        s.publish(ctx)
        saved=self.patch(12,0,assistant=CONFIG,connectionPlan={"telephony":"later","channels":[]})
        self.assertEqual(saved.status_code,200,saved.data)
        self.assertTrue(saved.data["steps"][10]["complete"],saved.data)
        result=self.client.post(URL+"submit/",{"revision":saved.data["revision"]},format="json")
        self.assertEqual(result.status_code,200,result.data)
        self.assertEqual(result.data["progress"],100)
        self.assertEqual(result.data["moderator"]["status"],"queued")
        self.assertEqual(result.data["actualAiStatus"],"not_connected")
        self.assertEqual(self.client.post(URL+"submit/",{"revision":saved.data["revision"]},format="json").status_code,200)
        set_tenant(self.company.pk)
        self.assertEqual(m.Moderation.objects.filter(company=self.company).count(),1)
        self.assertTrue(m.Audit.objects.filter(company=self.company,action="onboarding.submit").exists())
        self.assertFalse(m.Outbox.objects.filter(company=self.company).exists())
