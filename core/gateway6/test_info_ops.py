"""Local/synthetic tests for read-only Gateway projections and publication."""
from types import SimpleNamespace
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from core import models as m, services as svc
from core.business_knowledge_models import KnowledgeEntry
from core.business_onboarding_models import AssistantConfigurationVersion
from core.middleware import set_tenant
from . import ops_info as info


class InfoOpsTests(TestCase):
    def setUp(self):
        self.a = m.Company.objects.create(name="Компания из рабочего черновика", status="active")
        self.b = m.Company.objects.create(name="Другая синтетическая компания", status="active")
        self.actor = get_user_model().objects.create_user(username="context-synthetic")
        self.context = SimpleNamespace(company=self.a, company_id=self.a.pk, now=timezone.now())
        self.branch = str(uuid4())
        self.removed = str(uuid4())
        self.srv = str(uuid4())
        self.employee = str(uuid4())
        self.foreign_branch = str(uuid4())
        self.id = str(uuid4())
        self.snapshot = {
            "fields": {"company.name": "Опубликованный контекст", "company.sphere": "service",
                       "company.description": "Чистое описание", "company.requisites": "never-in-context"},
            "branches": [{"id": self.branch, "name": "Филиал А", "address": "Адрес", "phones": ["+996 111111111"],
                          "hours": {"mon": [{"start":"09:00","end":"11:00"}]}, "email": "private@example.invalid"},
                         {"id": self.removed, "name": "Архивный", "archivedAt": "2025-01-01"}],
            "services": [{"id": self.srv, "name": "Услуга", "description": "Описание", "priceType": "exact",
                          "priceMin": 10050, "currency": "KGS", "durationMin": 15, "internal":"never-in-context"},
                         {"id": str(uuid4()), "name": "Неактивная", "active": False}],
            "staff": [{"id": self.employee, "branchId": self.branch, "name":"Приватное имя", "transferPhone":"+996 111111111",
                       "specialties":["Ремонт"], "languages":["ky"], "bookable":True}],
            "staffTransfer": [{"secret":"never-in-context"}],
            "faq": [{"question":"Как работает?", "shortAnswer":"Опубликованный ответ",
                     "longAnswer":"never-in-context", "source":"never-in-context"}],
            "knowledge": {"entries": [
                {"id":self.id, "kind":"instruction", "title":"Подготовка", "body":"Возьмите номер. support@example.invalid",
                 "assistantAllowed":True, "status":"ready", "archived":False, "sourceKind":""},
                {"id":str(uuid4()), "kind":"instruction", "title":"Запрещено", "body":"never-in-context",
                 "assistantAllowed":False, "status":"ready", "archived":False, "sourceKind":""},
                {"id":str(uuid4()), "kind":"document", "title":"Сырой файл", "body":"never-in-context",
                 "assistantAllowed":True, "status":"ready", "archived":False, "sourceKind":"pdf"},
                {"id":str(uuid4()), "kind":"promotion", "title":"Старая акция", "body":"never-in-context",
                 "assistantAllowed":True, "status":"ready", "archived":False, "sourceKind":"",
                 "promotionPeriod":"2010-01-01 — 2010-02-01"},
            ],"fragments":[{"text":"never-in-context"}]},
            "publication":{"author":"private@example.invalid"},
        }
        for co in (self.a, self.b):
            set_tenant(co.pk)
            m.Questionnaire.objects.create(
                company=co, version=4, status="published", published_at=self.context.now,
                snapshot=self.snapshot if co == self.a else {"branches":[{"id":self.foreign_branch,"name":"Филиал Б"}]},
            )
            m.Questionnaire.objects.create(company=co, version=5, snapshot={"fields":{"company.name":"never-in-context"}})
        set_tenant(self.a.pk)

    def read(self, name, data=None):
        funcs = {
            "get_company_info": (info.EmptyInput, info.CompanyResult, info.company_info),
            "get_branches": (info.BranchInput, info.BranchResult, info.branches),
            "get_services": (info.ServiceInput, info.ServicesResult, info.services),
            "get_prices": (info.ServiceInput, info.PriceResult, info.prices),
            "get_working_hours": (info.BranchInput, info.HoursResult, info.working_hours),
            "get_employees": (info.BranchInput, info.EmployeesResult, info.employees),
            "get_knowledge_base": (info.ListInput, info.KnowledgeResult, info.knowledge),
            "get_faq": (info.ListInput, info.FAQResult, info.faq),
            "get_assistant_config": (info.EmptyInput, info.AssistantResult, info.assistant_config),
        }
        input_form, output_form, callback = funcs[name]
        form = input_form(data=data or {})
        form.is_valid(raise_exception=True)
        raw = callback(self.context, form.validated_data)
        output = output_form(raw).data
        self.assertEqual(output["version"], 4)
        return output

    def test_all_nine_read_contracts_are_allowlisted_and_read_only(self):
        expected = {"get_company_info", "get_branches", "get_services", "get_prices", "get_working_hours",
                    "get_employees", "get_knowledge_base", "get_faq", "get_assistant_config"}
        self.assertEqual(set(info.OPERATIONS), expected)
        result = {}
        for name in expected:
            seen = len(m.Assistant.objects.filter(company=self.a))
            result[name] = self.read(name)
            self.assertEqual(m.Assistant.objects.filter(company=self.a).count(), seen)
        serialized = str(result)
        for value in ("never-in-context", "private@example.invalid", "support@example.invalid",
                      "Приватное имя", "Компания из рабочего черновика", "Старая акция", "Сырой файл",
                      "Филиал Б", "996 111111111"):
            self.assertNotIn(value, serialized)
        self.assertEqual(result["get_company_info"]["name"], "Опубликованный контекст")
        self.assertEqual(result["get_branches"]["items"][0]["id"], self.branch)
        self.assertEqual(result["get_services"]["items"][0]["durationMin"], 15)
        self.assertEqual(result["get_prices"]["items"][0]["amountMinMinor"], 10050)
        self.assertEqual(result["get_working_hours"]["items"][0]["hours"]["mon"][0]["start"], "09:00")
        self.assertEqual(result["get_employees"]["items"][0]["specialties"], ["Ремонт"])
        self.assertIn("[контакт скрыт]", result["get_knowledge_base"]["items"][0]["body"])
        self.assertEqual(result["get_faq"]["items"][0]["answer"], "Опубликованный ответ")
        self.assertEqual(result["get_assistant_config"]["configurationState"], "unavailable")
        self.assertEqual(result["get_assistant_config"]["providerState"], "not_connected_in_gateway")

    def test_foreign_and_archived_filters_absent_invalid_input_rejected(self):
        for operation in ("get_branches", "get_working_hours", "get_employees"):
            with self.assertRaises(NotFound):
                self.read(operation, {"branchId":self.foreign_branch})
            with self.assertRaises(NotFound):
                self.read(operation, {"branchId":self.removed})
        with self.assertRaises(ValidationError):
            self.read("get_branches", {"version":1})
        with self.assertRaises(ValidationError):
            self.read("get_faq", {"limit":100})
        with self.assertRaises(NotFound):
            self.read("get_prices", {"serviceId":str(uuid4())})
        self.assertEqual(self.read("get_faq", {"offset":1})["items"],[])

    def test_draft_only_has_no_context(self):
        m.Questionnaire.objects.filter(company=self.a, status="published").update(status="archived")
        with self.assertRaises(NotFound):
            info.company_info(self.context, {})

    def test_real_publication_pins_settings_and_does_not_leak_later_edits(self):
        old = m.Questionnaire.objects.get(company=self.a, version=4)
        self.assertNotIn("gatewayFacts", old.snapshot)
        draft = m.Questionnaire.objects.get(company=self.a, status="draft")
        fields = {f["key"]: ["Тест"] if f["kind"] in {"list","phones"} else "Тест"
                  for b in svc.BLOCKS for f in b["fields"]}
        fields.pop("promo.text",None); fields.pop("promo.dates",None)
        fields.update({"company.name":"Имя публикации", "company.sphere":"service", "style.languages":["ru","ky"]})
        draft.fields = fields
        draft.save(update_fields=["fields"])
        m.Membership.objects.create(company=self.a,user=self.actor,role="owner")
        ctx = SimpleNamespace(company=self.a,user=self.actor,META={},
                                 member=m.Membership.objects.get(company=self.a,user=self.actor))
        m.Service.objects.create(company=self.a,name="Опубликованная услуга",price_type="exact",price_min=2000)
        for i in range(10):
            m.Faq.objects.create(company=self.a,question=f"Вопрос {i}",short_answer="Ответ")
        KnowledgeEntry.objects.create(company=self.a,kind="instruction",title="Памятка",body="Обычный текст",
                                      assistant_allowed=True,status="ready")
        cfg = AssistantConfigurationVersion.objects.create(
            company=self.a,version=7,configuration={"mode":"leads","primaryLanguage":"ky","additionalLanguages":["ru"],
                                                      "tone":"friendly","secret":"never-in-context"})
        self.assertEqual(svc.publish(ctx),5)
        snapshot = m.Questionnaire.objects.get(company=self.a,status="published").snapshot
        self.assertEqual(snapshot["gatewayFacts"]["assistant"]["version"],cfg.version)
        cfg.configuration["tone"]="formal"
        cfg.save(update_fields=["configuration"])
        AssistantConfigurationVersion.objects.create(company=self.a,version=8,configuration={"mode":"off"})
        out = info.assistant_config(self.context,{})
        self.assertEqual(out["configurationVersion"],7)
        self.assertEqual(out["configuration"]["tone"],"friendly")
        self.assertEqual(out["configuration"]["configuredMode"],"leads")
        self.assertNotIn("never-in-context",str(out))
        self.assertEqual(info.knowledge(self.context,{"offset":0,"limit":20})["items"][0]["body"],"Обычный текст")
        self.assertEqual(svc.publish(ctx,rollback=4),6)
        self.assertEqual(info.assistant_config(self.context,{})["configurationState"],"unavailable")

    def test_pagination_respects_gateway_wire_budget(self):
        import json
        q = m.Questionnaire.objects.get(company=self.a,status="published")
        manual = {"kind":"instruction", "title":"С"*160, "body":"Я"*700,
                  "assistantAllowed":True, "status":"ready", "archived":False, "sourceKind":""}
        expected = [str(uuid4()) for _ in range(40)]
        q.snapshot["knowledge"]["entries"] = [{**manual, "id":pk} for pk in expected]
        # Build another published version rather than weakening immutability.
        m.Questionnaire.objects.filter(pk=q.pk).update(status="archived")
        m.Questionnaire.objects.create(company=self.a,status="published",version=6,
                                       published_at=self.context.now,snapshot=q.snapshot)
        collected = []
        offset = 0
        while offset is not None:
            result = info.knowledge(self.context,{"offset":offset,"limit":40})
            data = info.KnowledgeResult(result).data
            self.assertLess(len(json.dumps(data,ensure_ascii=False).encode()),32768)
            collected.extend(x["id"] for x in data["items"])
            offset = data["nextOffset"]
        self.assertEqual(collected,expected)

    def test_actual_gateway_entry_reads_same_snapshot_and_logs_only_metadata(self):
        from contextlib import contextmanager
        from datetime import timedelta
        from django.db import connection
        from django.test import override_settings
        from rest_framework.test import APIClient
        from core.auth import issue_session
        from core.gateway6.models import GatewayAudit, GatewayCall, GatewayConsent, GatewayTenantPolicy
        from core.platform5.plans_models import CompanyPlanAccess, PlanDefinition, PlanVersion

        now = self.context.now
        m.Membership.objects.create(company=self.a,user=self.actor,role="owner")
        m.MFADevice.objects.create(user=self.actor,confirmed=True,encrypted_secret="synthetic-placeholder")
        AssistantConfigurationVersion.objects.create(company=self.a,version=1,configuration={"mode":"leads"})
        p = PlanDefinition.objects.create(code="infowire")
        plan = PlanVersion.objects.create(plan=p,version=1,label="Контрольный",state="published",
                                          limits={"apiAccess":True,"assistantModes":["leads"],"channels":["widget"]})
        CompanyPlanAccess.objects.create(company=self.a,version=plan,active=True,
                                         starts_at=now-timedelta(hours=1),ends_at=now+timedelta(hours=1))
        conv = m.Conversation.objects.create(company=self.a,channel="widget",state="ai")
        GatewayTenantPolicy.objects.create(company=self.a,synthetic_enabled=True)
        consent = GatewayConsent.objects.create(company=self.a,conversation=conv,granted_by=self.actor,
                                                 expires_at=now+timedelta(minutes=10))
        client = APIClient()
        token = issue_session(self.actor,True)
        client.credentials(HTTP_AUTHORIZATION="Bearer "+token,HTTP_X_COMPANY_ID=str(self.a.pk))
        prefix = "/api/v1/ai-gateway/"

        @contextmanager
        def limited_runtime():
            if connection.vendor != "postgresql":
                yield
                return
            # Bootstrap only this disposable test DB, then use exact real RLS
            # rather than silently running Gateway under the test DB owner.
            with connection.cursor() as cursor:
                cursor.execute("CREATE ROLE stage6_info_runtime NOLOGIN NOSUPERUSER NOBYPASSRLS")
                cursor.execute("GRANT USAGE ON SCHEMA public TO stage6_info_runtime")
                cursor.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO stage6_info_runtime")
                cursor.execute("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO stage6_info_runtime")
                cursor.execute("SET LOCAL ROLE stage6_info_runtime")
                cursor.execute("SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user")
                self.assertEqual(cursor.fetchone(),("stage6_info_runtime",False,False))
            try:
                yield
            finally:
                with connection.cursor() as cursor:
                    cursor.execute("RESET ROLE")

        with limited_runtime(), override_settings(GATEWAY6_SYNTHETIC_ENABLED=True):
            start = client.post(prefix+"start/",{"conversationId":str(conv.pk)},format="json")
            self.assertEqual(start.status_code,200,start.data)
            session = start.data["sessionId"]
            request = {"sessionId":str(session),"operation":"get_company_info","arguments":{}}
            result = client.post(prefix+"invoke/",request,format="json")
            self.assertEqual(result.status_code,200,result.data)
            self.assertEqual(result.data["result"]["name"],"Опубликованный контекст")
            self.assertEqual(result.data["mode"],"synthetic")
            self.assertEqual(result["Cache-Control"],"private, no-store")
            set_tenant(self.a.pk)
            self.assertFalse(GatewayCall.objects.filter(company=self.a).exists())
            call = GatewayAudit.objects.get(company=self.a,operation="get_company_info")
            self.assertEqual(call.status,"succeeded")
            consent.revoked_at = now
            consent.save(update_fields=["revoked_at"])
            refused = client.post(prefix+"invoke/",request,format="json")
            self.assertEqual(refused.status_code,403,refused.data)
            self.assertNotIn("Опубликованный контекст",str(refused.data))
            client.credentials(HTTP_AUTHORIZATION="Bearer "+token,HTTP_X_COMPANY_ID=str(self.b.pk))
            outside = client.post(prefix+"invoke/",request,format="json")
            self.assertEqual(outside.status_code,404,outside.data)
            self.assertNotIn("Опубликованный контекст",str(outside.data))
