from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.exceptions import APIException

from .. import models as m
from ..auth import issue_session
from ..communications.inbox import start_thread
from ..communications.models_delivery import DeliveryJob
from ..middleware import set_tenant
from .plan_fixture import DEFAULT_LIMITS
from .plans_guard import current,emit_quota_warnings,recording_available
from .plans_models import CompanyPlanAccess,PlanAccessRevision,PlanVersion


PATH="/api/v1/platform-management/plans/"


class PlanTests(TestCase):
    def setUp(self):
        cache.clear()
        self.company=m.Company.objects.create(name="Synthetic plans",status="active")
        self.other=m.Company.objects.create(name="Synthetic other",status="active")
        users=get_user_model()
        self.platform=users.objects.create_user("platform-plans@example.invalid",is_staff=True,is_superuser=True)
        self.officer=users.objects.create_user("finance-plans@example.invalid",is_staff=True)
        self.officer.groups.add(Group.objects.get_or_create(name="allmanager.platform.finance")[0])
        self.owner=users.objects.create_user("tenant-plans@example.invalid")
        self.neighbor=users.objects.create_user("neighbor-plans@example.invalid")
        set_tenant(self.company.pk);m.Membership.objects.create(company=self.company,user=self.owner,role="owner")
        set_tenant(self.other.pk);m.Membership.objects.create(company=self.other,user=self.neighbor,role="owner")
        self.admin=self.for_user(self.platform)
        self.tenant=self.for_user(self.owner,self.company)

    def tearDown(self):
        cache.clear()

    def for_user(self,user,company=None,verified=True):
        client=APIClient()
        headers={"HTTP_AUTHORIZATION":"Bearer "+issue_session(user,verified)}
        if company:headers["HTTP_X_COMPANY_ID"]=str(company.pk)
        client.credentials(**headers)
        return client

    def plan(self, *, expected=0,state="draft", limits=None, **other):
        body={"code":"start","label":"Вымышленный старт","description":"Синтетика",
              "limits":limits or DEFAULT_LIMITS,"state":state,"reason":"Согласование TEST-PLANS-1",
              "expectedVersion":expected,**other}
        return self.admin.post(PATH,body,format="json")

    def assign(self,identifier,*,active=True,expected=0, target=None,**period):
        target=target or self.company
        body={"versionId":str(identifier),"expectedRevision":expected,"active":active,"reason":"Ручное изменение TEST-PLANS-2",**period}
        return self.admin.put(PATH+f"assignments/{target.pk}/",body,format="json")

    def test_catalog_versions_public_only_when_published_and_no_invented_prices(self):
        self.assertEqual(APIClient().get(PATH+"catalog/").data,[])
        first=self.plan()
        self.assertEqual(first.status_code,201,first.data)
        self.assertEqual(APIClient().get(PATH+"catalog/").data,[])
        self.assertEqual(self.plan(expected=0).status_code,409)
        new=self.plan(expected=1,state="published",limits={**DEFAULT_LIMITS,"branches":2})
        self.assertEqual(new.status_code,201,new.data)
        result=APIClient().get(PATH+"catalog/").data
        self.assertEqual((result[0]["version"],result[0]["priceMinor"]),(2,None))
        self.assertNotIn("limits",result[0])
        self.assertEqual(PlanVersion.objects.get(pk=first.data["id"]).limits["branches"],1)
        self.assertEqual(self.plan(expected=2,state="withdrawn").status_code,201)
        self.assertEqual(APIClient().get(PATH+"catalog/").data,[])

    def test_only_platform_owner_with_mfa_can_assign_and_foreign_tenant_cannot_inspect(self):
        plan=self.plan().data["id"]
        assignment=PATH+f"assignments/{self.company.pk}/"
        payload={"versionId":str(plan),"expectedRevision":0,"active":True,"reason":"Синтетический тест PLAN-RBAC"}
        for user,verified in [(self.officer,True),(self.owner,True),(self.platform,False)]:
            self.assertIn(self.for_user(user,verified=verified).put(assignment,payload,format="json").status_code,(401,403))
        self.assertEqual(self.assign(plan).status_code,200)
        neighbor=self.for_user(self.neighbor,self.company)
        self.assertEqual(neighbor.get(PATH+"current/").status_code,404)
        self.assertEqual(self.admin.get(PATH+"companies/").status_code,200)
        self.assertEqual(len(self.admin.get(assignment).data["history"]),1)

    def test_actual_branch_admission_allows_first_and_edit_but_rejects_second_and_re_activation_controls(self):
        plan=self.plan().data["id"]
        endpoint="/api/v1/org/branches/"
        self.assertEqual(self.assign(plan,active=False).status_code,200)
        self.assertEqual(self.tenant.post(endpoint,{"name":"Нельзя создать"},format="json").status_code,403)
        granted=self.assign(plan,active=True,expected=1)
        self.assertEqual(granted.status_code,200,granted.data)
        first=self.tenant.post(endpoint,{"name":"Первый филиал","address":"Синтетический адрес"},format="json")
        self.assertEqual(first.status_code,201,first.data)
        denied=self.tenant.post(endpoint,{"name":"Второй филиал"},format="json")
        self.assertEqual(denied.status_code,409,denied.data)
        self.assertEqual(denied.data["code"],"plan_limit_reached")
        changed=self.tenant.patch(endpoint+f"{first.data['id']}/",{"name":"Разрешённое изменение"},format="json")
        self.assertEqual(changed.status_code,200,changed.data)
        state=self.tenant.get(PATH+"current/").data
        self.assertEqual(state["usage"]["branches"],{"used":1,"limit":1,"threshold":100})
        self.assertEqual(state["revision"],2)
        set_tenant(self.company.pk)
        self.assertEqual(PlanAccessRevision.objects.filter(company=self.company).count(),2)

    def test_real_user_number_dialog_and_integration_actions_obey_assigned_limits(self):
        daily={**DEFAULT_LIMITS,"users":1,"numbers":1,"dialogs":1,"integrations":["google_sheets"]}
        plan=self.plan(limits=daily).data["id"]
        self.assertEqual(self.assign(plan).status_code,200)
        invitation=self.tenant.post("/api/v1/org/invitations/",{"email":"fixture-invite@example.invalid","role":"staff","delivery":"manual"},format="json")
        self.assertEqual(invitation.status_code,409,invitation.data)
        for status,suffix in [(200,101),(409,102)]:
            result=self.tenant.post("/api/v1/commands/createNumber/",{"args":[{"e164":f"+12025550{suffix}"}]},format="json")
            self.assertEqual(result.status_code,status,result.data)
        first=start_thread(self.company.pk,"widget","synthetic-plan-widget")
        self.assertEqual(start_thread(self.company.pk,"widget","synthetic-plan-widget").pk,first.pk)
        for channel,key,status in [("widget","second-new",409),("telegram","blocked-unknown",403)]:
            with self.assertRaises(APIException) as caught:
                start_thread(self.company.pk,channel,key)
            self.assertEqual(caught.exception.status_code,status)
        integration=self.tenant.put("/api/v1/communications/sync/google_sheets/",{"target":"synthetic-approved-fixture"},format="json")
        self.assertEqual(integration.status_code,403,integration.data)
        self.assertEqual(integration.data["code"],"plan_api_unavailable")
        forbidden=self.tenant.post("/api/v1/business/clinic/tickets/",{},format="json")
        self.assertEqual(forbidden.status_code,403,forbidden.data)

    def test_actual_thresholds_and_persistent_deduplication(self):
        plan=self.plan(limits={**DEFAULT_LIMITS,"branches":5}).data["id"]
        self.assertEqual(self.assign(plan).status_code,200)
        for n in range(4):self.assertEqual(self.tenant.post("/api/v1/org/branches/",{"name":f"Вымышленный {n}"},format="json").status_code,201)
        self.assertEqual(self.tenant.get(PATH+"current/").data["usage"]["branches"]["threshold"],80)
        set_tenant(self.company.pk);emit_quota_warnings(self.company.pk);emit_quota_warnings(self.company.pk)
        self.assertEqual(DeliveryJob.objects.filter(company=self.company,idempotency_key__contains="branches:80").count(),1)
        self.assertEqual(self.tenant.post("/api/v1/org/branches/",{"name":"Пятый"},format="json").status_code,201)
        set_tenant(self.company.pk);emit_quota_warnings(self.company.pk);emit_quota_warnings(self.company.pk)
        self.assertEqual(DeliveryJob.objects.filter(company=self.company,idempotency_key__contains="branches:100").count(),1)
        self.assertEqual(self.tenant.get(PATH+"current/").data["usage"]["branches"]["threshold"],100)

    def test_expired_access_and_audio_read_cutoff(self):
        plan=self.plan().data["id"]
        present=timezone.now()
        granted=self.assign(plan,startsAt=(present-timedelta(days=2)).isoformat(),endsAt=(present-timedelta(days=1)).isoformat())
        self.assertEqual(granted.status_code,200,granted.data)
        self.assertFalse(granted.data["active"])
        self.assertEqual(self.tenant.post("/api/v1/org/branches/",{"name":"Истекла активация"},format="json").status_code,403)
        set_tenant(self.company.pk)
        self.assertFalse(recording_available(self.company.pk,present-timedelta(days=31)))
        self.assertTrue(recording_available(self.company.pk,present-timedelta(days=2)))


    @override_settings(DEBUG=True)
    def test_real_synthetic_phone_route_limits_lines_and_measured_minutes(self):
        from ..communications.models_phone import PhonePolicy
        import os
        preset={**DEFAULT_LIMITS,"numbers":4,"lines":1,"minutes":1,
                "features":[*DEFAULT_LIMITS["features"],"phone"],"channels":["widget","phone"]}
        plan=self.plan(limits=preset).data["id"]
        self.assertEqual(self.assign(plan).status_code,200)
        set_tenant(self.company.pk)
        number=m.PhoneNumber.objects.create(company=self.company,e164="+12025550160",lines=4)
        PhonePolicy.objects.create(company=self.company,number=number,mode="operator",operator=self.owner,max_queue=3)
        route="/api/v1/communications/phone/fixture/route/"
        with patch.dict(os.environ,{"STAGE4_PHONE_SYNTHETIC":"1","STAGE4_PHONE_DEMO_TENANT":""}):
            def request(key):
                return self.tenant.post(route,{"numberId":str(number.pk),"externalId":key,
                    "direction":"inbound","caller":"+12025550161","pool":"work"},format="json")
            a=request("synthetic-plan-line-1")
            self.assertEqual(a.status_code,200,a.data)
            self.assertEqual(a.data["dispatch"],"assigned")
            b=request("synthetic-plan-line-2")
            self.assertEqual(b.status_code,200,b.data)
            self.assertEqual(b.data["dispatch"],"queued")
            set_tenant(self.company.pk)
            m.Call.objects.create(company=self.company,caller="+12025550162",state="ended",duration_s=61,ended_at=timezone.now())
            c=request("synthetic-plan-minutes-3")
            self.assertEqual(c.status_code,409,c.data)
            meter=self.tenant.get(PATH+"current/").data["usage"]
            self.assertEqual(meter["lines"]["used"],1)
            self.assertGreater(meter["minutes"]["used"],1)
