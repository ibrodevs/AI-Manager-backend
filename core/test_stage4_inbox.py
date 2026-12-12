"""End-to-end domain tests over ordinary, synthetic Inbox actors."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .communications import inbox
from .communications.models_delivery import DeliveryJob
from .communications.models_inbox import InboxAction, InboxThread
from .middleware import set_tenant

BASE="/api/v1/communications/inbox/"


class InboxTests(TestCase):
    def staff(self,name,company,role):
        actor=get_user_model().objects.create_user(username=name,first_name=name)
        member=m.Membership.objects.create(company=company,user=actor,role=role)
        http=APIClient()
        http.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_session(actor,role=='owner')}",
                         HTTP_X_COMPANY_ID=str(company.pk))
        return actor,member,http

    def setUp(self):
        self.company=m.Company.objects.create(name="Synthetic Inbox")
        self.neighbor=m.Company.objects.create(name="Independent tenant")
        self.admin,_,self.admin_api=self.staff("admin",self.company,"admin")
        self.one,self.one_membership,self.one_api=self.staff("one",self.company,"staff")
        self.two,self.two_membership,self.two_api=self.staff("two",self.company,"staff")
        _,_,self.other_api=self.staff("other",self.neighbor,"admin")
        _,_,self.billing_api=self.staff("billing",self.company,"accountant")
        self.conv,self.first,_=inbox.ingest(self.company.pk,"widget","fixture-widget-thread","visitor-first","Fixture message")
        self.path=BASE+f"{self.conv.pk}/"

    def post(self,client,tail,data):
        return client.post(self.path+tail+"/",data,format="json")

    def assign(self,user):
        result=self.post(self.admin_api,"action",{"action":"assign","assigneeId":user.pk})
        self.assertEqual(result.status_code,200,result.data)

    def test_inbound_replay_search_unread_and_archive_are_canonical(self):
        a,msg,new=inbox.ingest(self.company.pk,"widget","fixture-widget-thread","visitor-first","Fixture message")
        self.assertFalse(new)
        self.assertEqual(a.pk,self.conv.pk)
        self.assertEqual(msg.pk,self.first.pk)
        self.assertEqual(self.admin_api.get(BASE,{"channel":"widget","search":"Fixture"}).data["count"],1)
        self.assertEqual(self.other_api.get(BASE,{"search":"Fixture"}).data["count"],0)
        self.assertEqual(self.billing_api.get(BASE).status_code,403)
        self.assign(self.one)
        self.assertEqual(self.one_api.get(BASE,{"unread":"1"}).data["unread"],1)
        result=self.post(self.one_api,"read",{"through":str(self.first.pk)})
        self.assertEqual(result.status_code,204)
        self.assertEqual(self.one_api.get(BASE,{"unread":"1"}).data["count"],0)
        self.assertEqual(self.admin_api.get(BASE,{"unread":"1"}).data["unread"],1)
        _,second,_=inbox.ingest(self.company.pk,"widget","fixture-widget-thread","visitor-second","New fixture")
        self.assertEqual(self.one_api.get(self.path).data["messages"][-1]["id"],str(second.pk))
        self.assertEqual(self.one_api.get(self.path).data["unread"],1)
        self.assertEqual(self.post(self.one_api,"action",{"action":"close"}).status_code,200)
        self.assertEqual(self.one_api.get(BASE,{"scope":"archive"}).data["count"],1)
        self.assertEqual(self.post(self.one_api,"action",{"action":"reopen"}).data["state"],"operator")

    def test_widget_receives_real_reply_files_then_confirms_render(self):
        self.assign(self.one)
        upload=SimpleUploadedFile("agent.txt",b"Fixture attachment",content_type="text/plain")
        result=self.one_api.post(self.path+"reply/",{"idempotencyKey":"test-reply-file","body":"From operator","attachments":[upload]},format="multipart")
        self.assertEqual(result.status_code,201,result.data)
        reply=result.data["id"]
        self.assertEqual(result.data["status"],"saved_local")
        widget=inbox.widget_transcript(self.company.pk,self.conv.pk)
        self.assertEqual([m["body"] for m in widget["messages"]],["Fixture message","From operator"])
        self.assertEqual(widget["messages"][-1]["status"],"saved_local")
        f=widget["messages"][-1]["attachments"][0]
        self.assertEqual(bytes(inbox.widget_file(self.company.pk,self.conv.pk,f["id"]).content),b"Fixture attachment")
        self.assertEqual(inbox.widget_ack(self.company.pk,self.conv.pk,[reply]),1)
        self.assertEqual(inbox.widget_ack(self.company.pk,self.conv.pk,[reply]),0)
        self.assertEqual(self.one_api.get(self.path).data["messages"][-1]["status"],"delivered")
        response=self.one_api.get(self.path+f"files/{f['id']}/")
        self.assertEqual(response.content,b"Fixture attachment")
        self.assertEqual(response["Cache-Control"],"private, no-store")

    def test_transfer_and_access_revocation_recheck_every_file_and_detail(self):
        self.assign(self.one)
        _,incoming,_=inbox.ingest(self.company.pk,"widget","fixture-widget-thread","file-fixture",attachments=[{
            "name":"visitor.txt","media_type":"text/plain","content":b"Incoming synthetic file",
        }])
        f=self.one_api.get(self.path).data["messages"][-1]["attachments"][0]
        url=self.path+f"files/{f['id']}/"
        self.assertEqual(self.one_api.get(url).status_code,200)
        self.assertEqual(self.two_api.get(url).status_code,404)
        self.assertEqual(self.post(self.one_api,"action",{"action":"transfer","assigneeId":self.two.pk}).status_code,200)
        self.assertEqual(self.one_api.get(url).status_code,404)
        self.assertEqual(self.one_api.get(self.path).status_code,404)
        self.assertEqual(self.two_api.get(url).status_code,200)
        self.assertEqual(self.post(self.two_api,"read",{"through":str(incoming.pk)}).status_code,204)
        set_tenant(self.company.pk)
        self.two_membership.disabled_at=timezone.now()
        self.two_membership.save(update_fields=["disabled_at"])
        self.assertEqual(self.two_api.get(url).status_code,404)
        self.assertEqual(self.other_api.get(BASE).data["count"],0)
        self.assertIn("transfer",[x["kind"] for x in self.admin_api.get(self.path).data["history"]])

    def test_staff_creates_one_crm_lead_and_reply_is_idempotent(self):
        self.assign(self.one)
        a=self.post(self.one_api,"lead",{"title":"Follow up fixture"})
        b=self.post(self.one_api,"lead",{"title":"Follow up fixture"})
        self.assertEqual((a.status_code,b.status_code),(201,200))
        self.assertEqual(a.data["id"],b.data["id"])
        self.assertEqual(self.one_api.get(self.path).data["leadId"],a.data["id"])
        command=self.one_api.post("/api/v1/commands/createLeadFromChat/",{"args":[str(self.conv.pk),"Follow up fixture"]},format="json")
        self.assertEqual(command.status_code,200,command.data)
        self.assertEqual(command.data["id"],a.data["id"])
        a=self.post(self.one_api,"reply",{"idempotencyKey":"stable-reply","body":"One real local reply"})
        b=self.post(self.one_api,"reply",{"idempotencyKey":"stable-reply","body":"One real local reply"})
        self.assertEqual((a.status_code,b.status_code),(201,200))
        self.assertEqual(a.data["id"],b.data["id"])
        self.assertEqual(len([x for x in self.one_api.get(self.path).data["messages"] if x["direction"]=="out"]),1)

    def test_opt_out_and_manual_control_prevent_automatic_reply(self):
        self.assign(self.one)
        set_tenant(self.company.pk)
        m.Questionnaire.objects.create(company=self.company,version=1,status="published")
        with patch("core.assistant.get_providers") as provider:
            action=self.admin_api.post("/api/v1/assistant/turns/",{"message":"Synthetic request","conversationId":str(self.conv.pk),
                "turnId":"manual-control-fixture"},format="json")
            self.assertEqual(action.status_code,400,action.data)
            self.assertIn("оператор",action.data["detail"])
            provider.assert_not_called()
        set_tenant(self.company.pk)
        contact=m.Contact.objects.create(company=self.company,name="Shared fixture contact")
        inbox.ingest(self.company.pk,"widget","fixture-widget-thread","visitor-stop","Стоп",contact_id=contact.pk)
        second,_,_=inbox.ingest(self.company.pk,"widget","fixture-second-channel","another-widget","Follow up",contact_id=contact.pk)
        self.assertEqual(self.admin_api.post(BASE+f"{second.pk}/action/",
            {"action":"assign","assigneeId":self.one.pk},format="json").status_code,200)
        second_reply=self.one_api.post(BASE+f"{second.pk}/reply/",
            {"idempotencyKey":"blocked-on-related-thread","body":"Do not send"},format="json")
        self.assertEqual(second_reply.status_code,403)
        reply=self.post(self.one_api,"reply",{"idempotencyKey":"blocked-reply","body":"Do not send"})
        self.assertEqual(reply.status_code,403)
        self.assertTrue(self.one_api.get(self.path).data["optedOut"])
        self.assertEqual(self.post(self.one_api,"action",{"action":"release"}).data["state"],"ai")
        self.assertEqual(self.one_api.get(self.path).status_code,404)

    def test_worker_enqueues_at_ten_minutes_once_for_current_operator(self):
        from .communications.delivery_worker import tick
        self.assign(self.one)
        inbox.ingest(self.company.pk,"widget","fixture-widget-thread","new-for-assigned","Assigned inbound")
        t=timezone.now()
        set_tenant(self.company.pk)
        InboxThread.objects.filter(company=self.company,conversation=self.conv).update(last_activity_at=t-timedelta(minutes=9))
        self.assertEqual(inbox.remind_idle(self.company.pk,at=t),0)
        InboxThread.objects.filter(company=self.company,conversation=self.conv).update(last_activity_at=t-timedelta(minutes=11))
        self.assertEqual(inbox.remind_idle(self.company.pk,at=t),1)
        self.assertEqual(inbox.remind_idle(self.company.pk,at=t+timedelta(seconds=5)),0)
        tick(restrict_company=self.company.pk)
        set_tenant(self.company.pk)
        self.assertEqual(DeliveryJob.objects.filter(company=self.company,payload__event="inbox.idle",kind="notification.fanout").count(),1)
        self.assertEqual(m.Notification.objects.filter(company=self.company,user=self.one,kind="inbox.idle").count(),1)
        self.assertFalse(m.Notification.objects.filter(company=self.company,user=self.two,kind="inbox.idle").exists())
        self.assertEqual(m.Notification.objects.filter(company=self.company,user=self.one,kind="message.new").count(),1)
        self.assertFalse(m.Notification.objects.filter(company=self.company,user=self.two,kind="message.new").exists())
        self.assertTrue(InboxAction.objects.filter(company=self.company,conversation=self.conv,kind="idle_reminder").exists())
