import json
import time
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from core import models as m
from core.auth import issue_session
from core.telephony import sign_service_request
from core.communications.models_phone import PhoneCallback, PhoneLeg, PhoneMedia, PhonePolicy
from core.communications.phone_fixture import seed_phone_fixture
from core.communications.phone import recover_human_timeouts

API="/api/v1/communications/phone/"


class TelephoneTests(TestCase):
    def setUp(self):
        self.company=m.Company.objects.create(name="Phone synthetic A")
        self.other=m.Company.objects.create(name="Phone synthetic B")
        self.owner, self.client=self.account(self.company,"owner","owner-phone")
        self.staff, self.worker=self.account(self.company,"staff","staff-phone")
        self.visitor, self.outside=self.account(self.other,"owner","other-phone")
        self.number=m.PhoneNumber.objects.create(company=self.company,e164="+12025550128",trunk_id="local-signed-trunk",lines=1)
        PhonePolicy.objects.create(company=self.company,number=self.number,mode="operator",operator=self.staff,max_queue=1)

    @staticmethod
    def account(company,role,alias):
        user=get_user_model().objects.create_user(username=alias+"@example.invalid",email=alias+"@example.invalid")
        m.Membership.objects.create(company=company,user=user,role=role)
        c=APIClient(HTTP_AUTHORIZATION="Bearer "+issue_session(user,role=="owner"),HTTP_X_COMPANY_ID=str(company.pk))
        return user,c

    def route(self,key,direction="inbound"):
        body={"numberId":str(self.number.pk),"externalId":key,"direction":direction,"caller":"+12025550129","pool":"work"}
        return self.client.post(API+"fixture/route/",body,format="json")

    def event(self,key,event,seq=1):
        body={"numberId":str(self.number.pk),"externalId":key,"eventId":key+"-"+str(seq),
              "event":event,"sequence":seq,"pool":"work"}
        return self.client.post(API+"fixture/events/",body,format="json")

    @override_settings(DEBUG=True)
    @patch.dict("os.environ",{"STAGE4_PHONE_SYNTHETIC":"1"})
    def test_routes_queue_and_callback_one_per_call(self):
        first=self.route("phone-first")
        queued=self.route("phone-second")
        overflow=self.route("phone-overflow")
        self.assertEqual(first.status_code,200,first.data)
        self.assertEqual(first.data["dispatch"],"assigned")
        self.assertEqual(queued.data["dispatch"],"queued")
        self.assertEqual(overflow.data["dispatch"],"callback")
        self.assertIs(first.data["outboundConnection"],False)
        self.assertFalse(self.route("phone-first").data["created"])
        missed=self.event("phone-first","missed")
        self.assertEqual(missed.status_code,200,missed.data)
        self.assertTrue(self.event("phone-first","missed").data["duplicate"])
        self.assertEqual(self.route("phone-second").data["dispatch"],"assigned")
        lead1=self.client.post(API+f"calls/{first.data['id']}/callback/").data["leadId"]
        lead2=self.client.post(API+f"calls/{first.data['id']}/callback/").data["leadId"]
        self.assertEqual(lead1,lead2)
        self.assertEqual(PhoneCallback.objects.filter(company=self.company).count(),2)
        self.assertEqual(m.Lead.objects.filter(company=self.company,source="call").count(),2)
        self.assertEqual(m.CallEvent.objects.filter(company=self.company,kind="human.missed").count(),1)

    @override_settings(DEBUG=True)
    @patch.dict("os.environ",{"STAGE4_PHONE_SYNTHETIC":"1"})
    def test_outbound_transfer_and_dispositions_are_real_flags(self):
        call=self.route("outgoing-1","outbound").data["id"]
        for seq,kind in enumerate(("answered","transfer_started","transferred","completed"),1):
            res=self.event("outgoing-1",kind,seq)
            self.assertEqual(res.status_code,200,res.data)
        row=self.client.get(API+f"calls/{call}/").data
        self.assertEqual((row["direction"],row["disposition"],row["state"]),("outbound","transferred","ended"))
        self.assertEqual([x["status"] for x in row["transfers"]],["answered"])
        self.assertEqual(len(row["events"]),4)
        self.assertEqual(self.client.get(API+"calls/",{"direction":"inbound"}).data["count"],0)
        self.assertEqual(self.client.get(API+"calls/",{"disposition":"transferred"}).data["count"],1)

    @override_settings(DEBUG=False)
    @patch.dict("os.environ",{"STAGE4_SYNTHETIC_ONLY":"1","STAGE4_PHONE_SYNTHETIC":"1"})
    def test_recording_reauth_after_assignment_revocation_and_production_fixture_closed(self):
        call=seed_phone_fixture(self.company,self.owner)
        self.assertEqual(seed_phone_fixture(self.company,self.owner),call)
        row=self.client.get(API+f"calls/{call}/").data
        self.assertEqual(row["disposition"],"missed")
        record=row["recordings"][0]["id"]
        path=API+f"calls/{call}/recordings/{record}/"
        self.assertEqual(self.outside.get(path).status_code,404)
        self.assertEqual(self.worker.get(path).status_code,404)
        response=self.client.patch(API+f"calls/{call}/",{"assigneeId":self.staff.pk},format="json")
        self.assertEqual(response.status_code,200,response.data)
        owner_download=self.client.get(path+"?download=1")
        staff_audio=self.worker.get(path)
        self.assertEqual(staff_audio.status_code,200)
        self.assertEqual(staff_audio.content,owner_download.content)
        self.assertIn("attachment",owner_download["Content-Disposition"])
        self.assertIn("no-store",owner_download["Cache-Control"])
        self.assertEqual(self.worker.post(API+f"calls/{call}/notes/",{"text":"Synthetic operator note"},format="json").status_code,201)
        m.Membership.objects.filter(company=self.company,user=self.staff).update(disabled_at=timezone.now())
        self.assertEqual(self.worker.get(path).status_code,404)
        self.assertEqual(self.worker.get(API+f"calls/{call}/").status_code,404)
        self.assertEqual(self.route("prod-fixture-closed").status_code,404)
        self.assertEqual(PhoneMedia.objects.count(),1)

    @override_settings(VOICE_SERVICE_KEYS={"local-fixture-key":"test-only-no-external-connection"})
    @patch.dict("os.environ",{"STAGE4_PHONE_GATEWAYS_JSON":'{"local-fixture-key":["local-signed-trunk"]}'})
    def test_signed_provider_contract_in_local_request_only(self):
        m.ServiceCredential.objects.create(key_id="local-fixture-key",scope="phone-human")
        url=API+"gateway/route/"
        raw=json.dumps({"dialed":self.number.e164,"trunkId":"local-signed-trunk","externalId":"contract-fixture",
                        "direction":"inbound","caller":"+12025550129"}).encode()
        stamp=str(int(time.time()))
        signature=sign_service_request("test-only-no-external-connection",stamp,"POST",url,raw)
        reply=APIClient().post(url,raw,content_type="application/json",HTTP_X_SERVICE_KEY_ID="local-fixture-key",
                               HTTP_X_SERVICE_TIMESTAMP=stamp,HTTP_X_SERVICE_SIGNATURE=signature)
        self.assertEqual(reply.status_code,200,reply.data)
        self.assertEqual((reply.data["source"],reply.data["route"],reply.data["outboundConnection"]),("gateway","operator",False))
        self.assertEqual(PhoneLeg.objects.filter(source="gateway").count(),1)

    @override_settings(DEBUG=True)
    @patch.dict("os.environ",{"STAGE4_PHONE_SYNTHETIC":"1"})
    def test_worker_recovery_adds_single_internal_callback(self):
        call_id=self.route("expire-contact").data["id"]
        call=m.Call.objects.get(pk=call_id)
        call.state="failed"
        call.end_reason="gateway_lost"
        call.save(update_fields=["state","end_reason"])
        self.assertEqual(recover_human_timeouts(),1)
        self.assertEqual(recover_human_timeouts(),0)
        self.assertEqual(PhoneCallback.objects.filter(call=call).count(),1)
        from core.communications.models_delivery import DeliveryJob
        self.assertEqual(DeliveryJob.objects.filter(
            company=self.company, kind="notification.fanout", idempotency_key=f"notify:call.missed:call:{call.pk}:missed"
        ).count(),1)
