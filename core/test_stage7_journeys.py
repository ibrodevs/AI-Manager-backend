"""Stage 7 linked end-to-end API journeys with synthetic people and offline transports.

Only identity code delivery and an approved integration transport are doubles.
Django URLs, password/MFA, access rules, records, worker and notifications are real.
"""
from unittest.mock import patch
from uuid import uuid4

import pyotp

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import models as m, services as s
from .auth import cipher
from .communications.delivery_worker import tick
from .communications.models_delivery import DeliveryJob
from .communications.phone import receive_event
from .communications.phone_fixture import seed_phone_fixture
from .communications.sync import execute_approved_attempt
from .communications.sync_exchange import Authorization, WireResponse, run_exchange
from .gateway6.event_models import GatewayEvent
from .middleware import set_tenant
from .platform5.plan_fixture import DEFAULT_LIMITS
from .platform_access import PREFIX

ROOT = "/api/v1/"
AUTH = ROOT + "auth/"
ORG = ROOT + "org/"
KB = ROOT + "business/knowledge/"
CRM = ROOT + "business/crm/"
STAFF = ROOT + "platform-management/"
COMMS = ROOT + "communications/"
SYNC = COMMS + "sync/google_sheets/"
PASSWORD = "Offline-Journey-Seven-2026!"
HOURS = {day: [{"start":"08:00", "end":"18:00"}] for day in ("mon","tue","wed","thu","fri","sat","sun")}


@override_settings(ALLOW_OUTBOUND_EMAIL=False, COMMUNICATIONS_OUTBOUND_ENABLED=False)
class Stage7LinkedJourneys(TestCase):
    def setUp(self):
        cache.clear()

    def tearDown(self):
        cache.clear()

    def checked(self, client, verb, url, status, data=None, *, multipart=False):
        opts = {} if data is None else {"data":data, "format":"multipart" if multipart else "json"}
        response = getattr(client, verb)(url, **opts)
        self.assertEqual(response.status_code, status, f"{verb.upper()} {url}: {getattr(response,'data',None)}")
        return response

    def post(self, client, url, data, status=200):
        return self.checked(client, "post", url, status, data).data

    def bearer(self, token, tenant=None):
        headers = {"HTTP_AUTHORIZATION":"Bearer "+token}
        if tenant is not None:
            headers["HTTP_X_COMPANY_ID"] = str(tenant.pk)
        return APIClient(**headers)

    def enroll(self, new_client, now):
        change = self.post(new_client, AUTH+"mfa/enroll/", {"currentPassword":PASSWORD})
        return self.post(APIClient(),AUTH+"mfa/verify/", {"challengeId":change["challengeId"],
              "otp":pyotp.TOTP(change["setupSecret"]).at(now)})["token"]

    def actor(self, prefix, company=None, role=None, *, department=None, platform_owner=False):
        email = f"j7-{prefix}@example.invalid"
        user = get_user_model().objects.create_user(username=email,email=email,password=PASSWORD,
                 is_staff=bool(department or platform_owner),is_superuser=platform_owner)
        if company is not None:
            set_tenant(company.pk)
            m.Membership.objects.create(company=company,user=user,role=role)
        if department:
            user.groups.add(Group.objects.get(name=PREFIX+department))
        mfa = department or platform_owner or role=="owner"
        if mfa:
            secret = pyotp.random_base32()
            m.MFADevice.objects.create(user=user,encrypted_secret=cipher().encrypt(secret.encode()).decode(),confirmed=True)
        now = timezone.now()
        with patch("django.utils.timezone.now",return_value=now):
            signed=self.post(APIClient(),AUTH+"login/",{"email":email,"password":PASSWORD})
            if mfa:
                signed=self.post(APIClient(),AUTH+"mfa/verify/",{"challengeId":signed["challengeId"],
                                "otp":pyotp.TOTP(secret).at(now)})
        return user,self.bearer(signed["token"],company)

    def test_registration_through_moderation_to_manual_activation(self):
        name="Stage 7 вымышленная компания"
        address="journey7-registration@example.invalid"
        now=timezone.now()
        anonymous=APIClient()
        with patch("core.identity.channel_status",return_value=True), patch("core.identity.send_contact_code") as capture:
            started=self.post(anonymous,AUTH+"register/",{"identifier":address,
                "password":PASSWORD,"acceptedTerms":True,"name":"Вымышленный владелец"},202)
            capture.assert_called_once()
            self.assertEqual(capture.call_args.args[:2],("email",address))
            registered=self.post(anonymous,AUTH+"register/complete/",{"challengeId":started["challengeId"],"code":capture.call_args.args[2]})
        with patch("django.utils.timezone.now",return_value=now):
            owner_token=self.enroll(self.bearer(registered["token"]),now)
        owner=self.bearer(owner_token)
        create=self.post(owner,ORG+"companies/",{"name":name,"sphere":"service","country":"KG","timezone":"Asia/Bishkek",
                         "contactEmail":"journey7-company@example.invalid","hours":HOURS},201)
        company=m.Company.objects.get(pk=create["id"])
        owner=self.bearer(owner_token,company)
        branch=self.post(owner,ORG+"branches/",{"name":"Вымышленный филиал","address":"Вымышленная улица","hours":HOURS},201)

        def command(name, *args):
            return self.post(owner,ROOT+"commands/"+name+"/",{"args":list(args)})

        staff=command("upsertStaff",[{"name":"Вымышленный сотрудник","hours":HOURS}])[0]
        command("upsertServices",[{"name":"Вымышленная услуга","priceType":"exact","priceMin":24000,"durationMin":30,
                                  "staffIds":[str(staff["id"])],"branchIds":[str(branch["id"])]}])
        command("upsertFaq",[{"question":f"Вымышленный вопрос {i+1}?", "shortAnswer":"Уточнить у сотрудника."} for i in range(10)])
        self.assertEqual(len(s.BLOCKS),15)
        fields={}
        for block in s.BLOCKS:
            for f in block["fields"]:
                if f["level"]!="required":
                    continue
                samples={"list":["Образец"],"hours":{"mon":[["08:00","18:00"]]},"phones":["+12025550124"]}
                fields[f["key"]]=samples.get(f["kind"],(f.get("options") or ["Синтетический ответ"])[0])
        fields.update({"company.name":name,"company.name_stress":"СинтЕтика","company.sphere":"service",
             "company.description":"Вымышленный сервис","branch.address":"Вымышленная улица",
             "style.greeting":"Здравствуйте. Это тестовая компания.","style.languages":["ru"],
             "handoff.how":"callback","client.required":["Способ связи"],"payment.methods":["Оплата на месте"],
             "stop.never_promise":["Гарантия результата"]})
        self.post(owner,KB+"questionnaire/",{"fields":fields})
        self.assertEqual(command("publishQuestionnaire"),1)
        published=self.checked(owner,"get",KB+"published/",200).data
        self.assertEqual(published["version"],1)
        self.assertEqual(len(published["services"]),1)
        onboarding=ROOT+"business/onboarding/"
        options={"name":"Вымышленный помощник","primaryLanguage":"ru","additionalLanguages":[],"voice":"warm",
            "tone":"formal","greeting":"Вымышленный сервис","answerStyle":"Кратко","rules":"Не обещать цену",
            "hours":HOURS,"stopTopics":["Онлайн оплата"],"complaintRules":"Передать жалобу",
            "handoffRules":"Передать оператору","endingRules":"Поблагодарить","mode":"off"}
        saved=self.checked(owner,"patch",onboarding,200,{"step":11,"revision":0,"assistant":options,
                "connectionPlan":{"telephony":"later","channels":[]}}).data
        self.assertEqual(saved["actualAiStatus"],"not_connected")

        review=STAFF+"moderation/"
        start=self.checked(owner,"get",review+"owner/",200).data
        self.assertEqual(start["missing"],[])
        initial=self.post(owner,review+"owner/",{"action":"prepare","revision":start["revision"]})
        queued=self.post(owner,review+"owner/",{"action":"submit","revision":initial["revision"]})
        self.assertEqual(queued["state"],"queued")
        _,moderator=self.actor("moderator",department="moderator")
        approved=self.post(moderator,review+f"{company.pk}/decision/",{"reason":"Проверка синтетической компании",
                  "decision":"approved","note":"Вымышленная анкета проверена","revision":queued["revision"],"checklist":dict.fromkeys(queued["checks"],True)})
        self.assertEqual(approved["state"],"approved")
        self.assertFalse(approved["externalActivation"])
        _,platform=self.actor("platform",platform_owner=True)
        plan=self.post(platform,STAFF+"plans/",{"code":"start","label":"Синтетический тариф",
               "limits":DEFAULT_LIMITS,"state":"draft","reason":"Синтетическое подтверждение","expectedVersion":0},201)
        active=self.checked(platform,"put",STAFF+f"plans/assignments/{company.pk}/",200,
                {"versionId":plan["id"],"expectedRevision":0,"active":True,"reason":"Ручная синтетическая активация"})
        self.assertTrue(active.data["active"])
        snapshot=self.checked(owner,"get",STAFF+"plans/current/",200).data
        self.assertTrue(snapshot["active"])
        over=self.checked(owner,"post",ORG+"branches/",409,{"name":"Лишний синтетический филиал"})
        self.assertEqual(over.data["code"],"plan_limit_reached")
        for state,status in [("suspended",404),("active",200)]:
            self.checked(platform,"patch",STAFF+f"control/companies/{company.pk}/",200,
                                   {"status":state,"reason":"Проверка ограничений синтетики"})
            self.checked(owner,"get",ROOT+"read/getCompany/",status)
        company.refresh_from_db()
        self.assertEqual(company.ai_mode,"off")

    def test_open_session_revocation_removes_file_access_only_in_selected_tenant(self):
        company=m.Company.objects.create(name="Вымышленная A",status="active")
        neighbor=m.Company.objects.create(name="Вымышленная B",status="active")
        _,owner=self.actor("rights-owner",company,"owner")
        operator,staff=self.actor("rights-operator",company,"staff")
        _,visitor=self.actor("rights-neighbor",neighbor,"admin")
        set_tenant(neighbor.pk)
        m.Membership.objects.create(company=neighbor,user=operator,role="staff")
        same_session_neighbor=APIClient(HTTP_AUTHORIZATION=staff.defaults["HTTP_AUTHORIZATION"],HTTP_X_COMPANY_ID=str(neighbor.pk))
        contact=self.post(staff,CRM+"contacts/",{"name":"Вымышленный клиент","email":"lead@example.invalid"},201)
        lead=self.post(staff,CRM+"leads/",{"title":"Вымышленное назначение","contactId":contact["id"]},201)
        path=CRM+f"leads/{lead['id']}/files/"
        fid=self.checked(staff,"post",path,201,{"file":SimpleUploadedFile("synthetic.txt",b"synthetic fixture","text/plain")},
             multipart=True).data["id"]
        file_url=path+fid+"/"
        allowed=self.checked(staff,"get",file_url,200)
        self.assertEqual(allowed.content,b"synthetic fixture")
        self.assertEqual(allowed["Cache-Control"],"private, no-store")
        denied=self.checked(visitor,"get",file_url,404)
        self.assertNotIn(b"synthetic fixture",denied.content)
        set_tenant(company.pk)
        member=m.Membership.objects.get(company=company,user=operator)
        self.checked(owner,"patch",ORG+f"members/{member.pk}/",200,{"active":False})
        self.checked(staff,"get",file_url,404)
        self.checked(same_session_neighbor,"get",CRM+"leads/",200)
        self.checked(owner,"get",file_url,200)

    def test_provider_outage_preserves_source_notifies_once_and_allows_reviewed_read_retry(self):
        company=m.Company.objects.create(name="Вымышленный контур интеграций",status="active")
        neighbor=m.Company.objects.create(name="Вымышленный сосед",status="active")
        _,owner=self.actor("sync-owner",company,"owner")
        _,other=self.actor("sync-neighbor",neighbor,"owner")
        contact=self.post(owner,CRM+"contacts/",{"name":"Вымышленная заявка клиента","email":"contact@example.invalid"},201)
        lead=self.post(owner,CRM+"leads/",{"title":"Локальная синтетическая заявка","contactId":contact["id"]},201)
        self.checked(owner,"put",SYNC,201,{"target":"stage7-synthetic-sheet"})
        identifier=self.post(owner,SYNC+"mappings/",{"localId":str(lead["id"]),"remoteId":"row2"},201)["id"]
        payload={"mappingId":identifier,"eventId":str(uuid4()),"expectedRevision":1}
        first=self.post(owner,SYNC+"attempts/",payload,201)
        self.assertEqual(first["status"],"awaiting_external")
        self.assertEqual(self.post(owner,SYNC+"attempts/",payload)["id"],first["id"])
        grant=Authorization("google_sheets","stage7-synthetic-sheet",True)
        with patch("core.communications.sync_exchange.run_exchange", wraps=run_exchange) as exchange:
            def unavailable(request):
                self.assertEqual(request.method,"GET")  # never retry a potentially committed external write
                return WireResponse(503,{}, {})
            def execute(which,wire):
                return execute_approved_attempt(company.pk,which,authorized_company_id=company.pk,
                     authorization=grant,transport=wire,sheets_range="Lab!A2:C2")
            self.assertEqual(execute(first["id"],unavailable),"retry")
            self.assertEqual(execute(first["id"],unavailable),"retry")
            self.assertEqual(exchange.call_count,1)
            history=self.checked(owner,"get",SYNC,200).data["history"]
            self.assertEqual((history[0]["id"],history[0]["status"],history[0]["externalDelivery"]),(first["id"],"retry",False))
            self.assertEqual(history[0]["reason"],"provider_read_failed")
            self.assertEqual(self.checked(owner,"get",CRM+f"leads/{lead['id']}/",200).data["contactId"],contact["id"])
            set_tenant(company.pk)
            self.assertTrue(GatewayEvent.objects.filter(company=company,kind="integration.failed",object_id=first["id"]).exists())
            self.assertEqual(DeliveryJob.objects.filter(company=company,idempotency_key=f"notify:integration.error:sync-attempt:{first['id']}").count(),1)
            self.assertEqual(tick(company.pk)["failed"],0)
            feed=self.checked(owner,"get",COMMS+"notifications/",200).data
            self.assertEqual(sum(item["event"]=="integration.error" for item in feed),1)
            self.assertEqual(self.checked(other,"get",COMMS+"notifications/",200).data,[])
            # A new read attempt uses a new event after reviewing the API state, never the old write.
            new=self.post(owner,SYNC+"attempts/",{**payload,"eventId":str(uuid4()),"retryOf":first["id"]},201)
            self.assertNotEqual(first["id"],new["id"])
            def recovered(request):
                self.assertEqual(request.method,"GET")
                return WireResponse(200,{"values":[["row2","1","new"]]}, {})
            self.assertEqual(execute(new["id"],recovered),"read")
            self.assertEqual(exchange.call_count,2)
            recent=self.checked(owner,"get",SYNC,200).data["history"]
            self.assertEqual([(a["id"],a["status"],a["externalDelivery"]) for a in recent],
                             [(new["id"],"read",False),(first["id"],"retry",False)])


    @patch.dict("os.environ",{"STAGE4_SYNTHETIC_ONLY":"1"})
    def test_one_synthetic_phone_call_replay_media_assignment_lead_and_feed(self):
        company=m.Company.objects.create(name="Вымышленный телефонный контур",status="active")
        neighbor=m.Company.objects.create(name="Вымышленный сосед",status="active")
        owner_user,owner=self.actor("call-owner",company,"owner")
        employee,staff=self.actor("call-operator",company,"staff")
        _,other=self.actor("call-neighbor",neighbor,"admin")
        call=seed_phone_fixture(company,owner_user)
        set_tenant(company.pk)
        record=m.Call.objects.get(pk=call)
        self.assertEqual(record.state,"ended")
        replay=receive_event({"numberId":record.number_id,"pool":"work","externalId":"s4-synthetic-missed",
                     "eventId":"s4-synthetic-missed-end","event":"missed","sequence":1},source="synthetic",tenant=company)
        self.assertTrue(replay["duplicate"])
        self.assertEqual(str(replay["id"]),call)
        self.assertEqual(m.CallEvent.objects.filter(company=company,call=record,kind="human.missed").count(),1)
        route=COMMS+f"phone/calls/{call}/"
        details=self.checked(owner,"get",route,200).data
        aid=details["recordings"][0]["id"]
        media=route+f"recordings/{aid}/"
        self.checked(staff,"get",media,404)
        self.checked(other,"get",media,404)
        self.checked(owner,"patch",route,200,{"assigneeId":employee.pk})
        played=self.checked(staff,"get",media,200)
        self.assertEqual(played.content[:4],b"RIFF")
        self.assertIn("no-store",played["Cache-Control"])
        lead=self.post(owner,route+"callback/",{})["leadId"]
        self.assertEqual(self.post(owner,route+"callback/",{})["leadId"],lead)
        card=self.checked(owner,"get",CRM+f"leads/{lead}/",200).data
        self.assertEqual(card["source"],"phone")
        set_tenant(company.pk)
        self.assertEqual(m.Lead.objects.filter(company=company,source="call",source_id=call).count(),1)
        self.assertEqual(tick(company.pk)["failed"],0)
        self.assertEqual(sum(item["event"]=="call.missed" for item in self.checked(owner,"get",COMMS+"notifications/",200).data),1)
        self.assertEqual(self.checked(other,"get",COMMS+"notifications/",200).data,[])

    def test_widget_incoming_to_reply_receipt_crm_and_close_on_one_thread(self):
        from secrets import token_urlsafe
        company=m.Company.objects.create(name="Вымышленный чат",status="active")
        neighbor=m.Company.objects.create(name="Другой вымышленный чат",status="active")
        _,owner=self.actor("inbox-owner",company,"owner")
        operator,staff=self.actor("inbox-operator",company,"staff")
        _,outside=self.actor("inbox-neighbor",neighbor,"admin")
        origin="https://stage7-widget.example.invalid"
        config=self.checked(owner,"patch",COMMS+"widget/settings/",200,
                        {"enabled":True,"origins":[origin],"name":"Синтетический чат"}).data
        endpoint=COMMS+f"widget/public/{config['id']}/"
        public=APIClient(HTTP_ORIGIN=origin)
        visitor=self.post(public,endpoint+"session/",{"name":"Вымышленный посетитель",
                           "consent":True,"nonce":token_urlsafe(32)},201)
        public.credentials(HTTP_AUTHORIZATION="Widget "+visitor["token"])
        msg={"body":"Вымышленный вопрос посетителя","clientEventId":str(uuid4())}
        incoming=self.post(public,endpoint+"messages/",msg,201)
        self.assertEqual(self.post(public,endpoint+"messages/",msg)["id"],incoming["id"])
        inbox=COMMS+"inbox/"
        picked=self.checked(owner,"get",inbox,200).data["results"]
        self.assertEqual(len(picked),1)
        path=inbox+f"{picked[0]['id']}/"
        view=self.checked(owner,"get",path,200).data
        self.assertEqual(view["messages"][0]["id"],incoming["id"])
        self.checked(outside,"get",path,404)
        self.post(owner,path+"action/",{"action":"assign","assigneeId":operator.pk})
        reply={"idempotencyKey":"stage7-widget-reply","body":"Вымышленный ответ оператора"}
        sent=self.post(staff,path+"reply/",reply,201)
        self.assertEqual(sent["status"],"saved_local")
        self.assertEqual(self.post(staff,path+"reply/",reply)["id"],sent["id"])
        history=self.checked(public,"get",endpoint+"history/",200).data
        self.assertEqual([it["id"] for it in history["messages"]],[incoming["id"],sent["id"]])
        self.assertEqual(self.post(public,endpoint+"receipt/",{"ids":[sent["id"]]})["acknowledged"],1)
        self.assertEqual(self.post(public,endpoint+"receipt/",{"ids":[sent["id"]]})["acknowledged"],0)
        lead=self.post(staff,path+"lead/",{"title":"Вымышленная заявка из чата"},201)
        self.assertEqual(self.post(staff,path+"lead/",{"title":"Вымышленная заявка из чата"})["id"],lead["id"])
        self.assertEqual(self.checked(staff,"get",CRM+f"leads/{lead['id']}/",200).data["source"],"widget")
        set_tenant(company.pk)
        self.assertTrue(m.Lead.objects.filter(company=company,pk=lead["id"],source="chat",source_id=picked[0]["id"]).exists())
        self.post(staff,path+"action/",{"action":"close"})
        self.assertTrue(self.checked(public,"get",endpoint+"history/",200).data["closed"])
        self.assertEqual(self.checked(staff,"get",path,200).data["messages"][-1]["status"],"delivered")

    def test_crm_contact_assignment_close_appears_in_same_tenant_report(self):
        company=m.Company.objects.create(name="Вымышленный CRM",status="active",timezone="UTC")
        _,manager=self.actor("crm-manager",company,"admin")
        user,operator=self.actor("crm-operator",company,"staff")
        contact=self.post(manager,CRM+"contacts/",{"name":"Вымышленный контакт","email":"crm-client@example.invalid"},201)
        lead=self.post(manager,CRM+"leads/",{"title":"Вымышленная заявка для отчёта","contactId":contact["id"]},201)
        path=CRM+f"leads/{lead['id']}/"
        self.checked(operator,"get",path,404)
        assigned=self.checked(manager,"patch",path,200,{"assigneeId":str(user.pk)}).data
        self.assertEqual(assigned["assigneeId"],str(user.pk))
        self.assertEqual(self.checked(operator,"get",path,200).data["contactId"],contact["id"])
        for status in ("in_progress","awaiting_reply","scheduled","completed","closed"):
            snapshot=self.checked(operator,"patch",path,200,{"status":status}).data
            self.assertEqual(snapshot["status"],status)
        today=timezone.now().date().isoformat()
        report=self.checked(manager,"get",STAFF+f"analytics/?from={today}&to={today}",200).data
        leads=next(section["rows"] for section in report["sections"] if section["key"]=="leads")
        self.assertEqual({r["key"]:r["value"] for r in leads}["closed"],1)
        self.assertEqual(self.checked(manager,"get",path,200).data["history"][0]["after"]["status"],"closed")
