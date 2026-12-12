"""Only synthetic support roles and customer data; no external delivery."""
import uuid
from datetime import timedelta
from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .communications.models_delivery import CommunicationsWorkerHeartbeat
from .middleware import set_tenant
from .platform_access import PREFIX
from .platform5.access_models import PlatformOperationAudit
from .platform5.support_models import SupportIndex, SupportReply, SupportTicket

ROOT="/api/v1/platform-management/support/"
REASON=quote("Проверка синтетического обращения")


class SupportTests(TestCase):
    def person(self,name,company=None,role="owner",department=None):
        user=get_user_model().objects.create_user(username=name,email=name+"@example.invalid",first_name=name,is_staff=bool(department))
        if department:
            user.groups.add(Group.objects.get_or_create(name=PREFIX+department)[0])
        if company:
            set_tenant(company.pk)
            m.Membership.objects.create(company=company,user=user,role=role)
        client=APIClient()
        headers={"HTTP_AUTHORIZATION":"Bearer "+issue_session(user,role=="owner" or bool(department))}
        if company:
            headers["HTTP_X_COMPANY_ID"]=str(company.pk)
        client.credentials(**headers)
        return user,client

    def setUp(self):
        self.company=m.Company.objects.create(name="Support fixture company")
        self.other=m.Company.objects.create(name="Separate synthetic customer")
        self.owner,self.client_api=self.person("client",self.company)
        self.requester,self.staff_api=self.person("requester",self.company,"staff")
        self.colleague,self.colleague_api=self.person("colleague",self.company,"staff")
        self.support,self.support_api=self.person("support",department="support")
        self.finance,self.finance_api=self.person("finance",department="finance")
        self.other_owner,self.other_api=self.person("neighbor",self.other)

    def open(self,client,**extra):
        default={"requestId":str(uuid.uuid4()),"subject":"Fixture topic with private text","category":"technical",
                 "priority":"high","body":"This file belongs to the requesting company","consentToTicketSharing":True}
        response=client.post(ROOT+"client/",{**default,**extra},format="json")
        self.assertEqual(response.status_code,201,response.data)
        return response.data

    def internal(self,client,path,reason=REASON):
        return client.get(ROOT+path,HTTP_X_SUPPORT_REASON=reason)

    def test_full_ticket_lifecycle_with_explicit_reason_and_local_reply_notification(self):
        item=self.open(self.staff_api)
        cid=item["id"]
        admin_queue=self.support_api.get(ROOT+"internal/")
        self.assertEqual(admin_queue.status_code,200,admin_queue.data)
        self.assertEqual(admin_queue.data["results"][0]["id"],cid)
        self.assertNotIn("subject",admin_queue.data["results"][0])
        self.assertNotIn("companyName",admin_queue.data["results"][0])
        self.assertEqual(self.finance_api.get(ROOT+"internal/").status_code,403)
        internal=f"internal/{cid}/"
        self.assertEqual(self.internal(self.support_api,internal,reason="").status_code,400)
        self.assertEqual(self.internal(self.finance_api,internal).status_code,403)
        selected=self.internal(self.support_api,internal)
        self.assertEqual(selected.status_code,200,selected.data)
        self.assertEqual(selected.data["companyName"],self.company.name)
        self.assertIsNotNone(selected.data["consentAt"])
        self.assertEqual(self.colleague_api.get(ROOT+f"client/{cid}/").status_code,404)
        self.assertEqual(self.other_api.get(ROOT+f"client/{cid}/").status_code,404)
        self.assertEqual(self.support_api.get(ROOT+f"client/{cid}/").status_code,404)

        response=self.support_api.post(ROOT+internal+"action/",
            {"action":"assign","specialistId":self.support.pk},format="json",HTTP_X_SUPPORT_REASON=REASON)
        self.assertEqual(response.status_code,200,response.data)
        self.assertEqual(response.data["specialist"],"support")
        reply_input={"requestId":str(uuid.uuid4()),"body":"Support fixture reply"}
        reply=self.support_api.post(ROOT+internal+"reply/",reply_input,format="json",HTTP_X_SUPPORT_REASON=REASON)
        self.assertEqual(reply.status_code,201,reply.data)
        dup=self.support_api.post(ROOT+internal+"reply/",reply_input,format="json",HTTP_X_SUPPORT_REASON=REASON)
        self.assertEqual(dup.status_code,200,dup.data)
        self.assertEqual(dup.data["id"],reply.data["id"])
        data=self.staff_api.get(ROOT+f"client/{cid}/").data
        self.assertEqual(data["messages"][-1]["body"],"Support fixture reply")
        self.assertEqual(data["state"],"waiting_client")
        self.assertIsNotNone(data["firstResponseAt"])
        self.assertNotIn("specialistId",data["history"][0]["current"])
        set_tenant(self.company.pk)
        notes=m.Notification.objects.filter(company=self.company,user=self.requester,kind="support_reply")
        self.assertEqual(notes.count(),1)
        self.assertEqual(notes.get().href,f"/app/support?open={cid}")
        accepted=self.staff_api.post(ROOT+f"client/{cid}/action/",{"action":"close"},format="json")
        self.assertEqual(accepted.data["state"],"closed")
        retry=self.staff_api.post(ROOT+f"client/{cid}/reply/",{"requestId":str(uuid.uuid4()),"body":"Needs reopen"},format="json")
        self.assertEqual(retry.status_code,409,retry.data)
        reopened=self.staff_api.post(ROOT+f"client/{cid}/action/",{"action":"reopen"},format="json")
        self.assertEqual(reopened.data["state"],"waiting_support")
        log=PlatformOperationAudit.objects.filter(target_type="support_ticket",target_id=cid)
        self.assertTrue(log.filter(action="support.ticket_view",reason="Проверка синтетического обращения").exists())
        self.assertTrue(log.filter(action="support.ticket_reply").exists())

    def test_attachments_are_private_and_support_loses_access_when_department_removed(self):
        response=self.client_api.post(ROOT+"client/",{
            "requestId":str(uuid.uuid4()),"subject":"Fixture file case","category":"account","priority":"normal",
            "body":"Attached fixture","files":[SimpleUploadedFile("fixture.txt",b"Private fixture",content_type="text/plain")],
            "consentToTicketSharing":"true"},format="multipart")
        self.assertEqual(response.status_code,201,response.data)
        cid=response.data["id"]
        entry=self.client_api.get(ROOT+f"client/{cid}/").data["messages"][0]["files"][0]
        suffix=f"{cid}/files/{entry['id']}/"
        company_file=self.client_api.get(ROOT+"client/"+suffix)
        self.assertEqual(company_file.content,b"Private fixture")
        self.assertIn("attachment",company_file.headers["Content-Disposition"])
        self.assertEqual(company_file.headers["Cache-Control"],"private, no-store")
        self.assertEqual(self.other_api.get(ROOT+"client/"+suffix).status_code,404)
        self.assertEqual(self.internal(self.finance_api,"internal/"+suffix).status_code,403)
        self.assertEqual(self.internal(self.support_api,"internal/"+suffix).content,b"Private fixture")
        self.assertTrue(PlatformOperationAudit.objects.filter(action="support.file_download",target_id=cid,
            metadata__fileId=entry["id"]).exists())
        self.support.groups.clear()
        self.assertEqual(self.internal(self.support_api,"internal/"+suffix).status_code,403)
        self.assertEqual(self.internal(self.support_api,f"internal/{cid}/").status_code,403)

    def test_consent_atomic_retry_and_no_tenant_impersonation(self):
        data={"requestId":str(uuid.uuid4()),"subject":"Retry safe fixture","category":"other",
              "priority":"normal","body":"First message","consentToTicketSharing":False}
        error=self.client_api.post(ROOT+"client/",data,format="json")
        self.assertEqual(error.status_code,400)
        set_tenant(self.company.pk)
        self.assertFalse(SupportTicket.objects.filter(company=self.company).exists())
        data["consentToTicketSharing"]=True
        saved=self.client_api.post(ROOT+"client/",data,format="json")
        replay=self.client_api.post(ROOT+"client/",data,format="json")
        self.assertEqual((saved.status_code,replay.status_code),(201,200))
        self.assertEqual(saved.data["id"],replay.data["id"])
        self.assertEqual(SupportIndex.objects.count(),1)
        set_tenant(self.company.pk)
        self.assertEqual(SupportReply.objects.filter(company=self.company).count(),1)
        self.assertEqual(self.support_api.get("/api/v1/read/getCompany/",HTTP_X_COMPANY_ID=str(self.company.pk)).status_code,404)
        self.assertEqual(self.support_api.post(ROOT+"impersonate/",{"ticketId":saved.data["id"]},format="json").status_code,404)

    def test_help_and_service_health_are_truthful_about_unverified_externals(self):
        help_result=self.client_api.get(ROOT+"help/",{"search":"файл"})
        self.assertEqual(help_result.status_code,200)
        self.assertTrue(any(x["id"]=="attachments" for x in help_result.data["articles"]))
        fresh=CommunicationsWorkerHeartbeat.objects.create(name="communications",checked_at=timezone.now())
        result=self.client_api.get(ROOT+"status/")
        self.assertEqual(result.status_code,200)
        values={x["key"]:x["state"] for x in result.data["components"]}
        self.assertEqual(values["database"],"available")
        self.assertEqual(values["communicationsWorker"],"heartbeat_recent")
        self.assertEqual(values["externalProviders"],"not_verified")
        fresh.checked_at=timezone.now()-timedelta(minutes=15)
        fresh.save(update_fields=["checked_at"])
        values={x["key"]:x["state"] for x in self.client_api.get(ROOT+"status/").data["components"]}
        self.assertEqual(values["communicationsWorker"],"stale")
