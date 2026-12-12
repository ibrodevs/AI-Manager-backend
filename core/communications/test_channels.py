import hashlib
import hmac
import json
from datetime import timedelta
from time import time
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.test import TestCase,override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from .. import models as m
from ..auth import issue_session
from ..middleware import set_tenant
from .channels import dispatch_inbox_message
from .channels_protocol import PROVIDERS
from .channels_transport import official_send
from .delivery import Outcome,enqueue
from .models_channels import ChannelBinding
from .models_delivery import DeliveryJob
from .models_inbox import InboxFile

BASE="/api/v1/communications/channels/"
SECRET="synthetic_verification_only"
SIGNING="synthetic_signing_only"
ACCOUNT="123456"


def fixture(provider,*,outcome=None):
    epoch=int(time())
    if provider=="telegram":
        return {"update_id":123,"message":{"chat":{"id":23456,"type":"private"},"from":{"id":23456},"date":epoch,"text":"Synthetic Telegram"}}
    if provider=="vk":
        return {"type":"message_new","group_id":int(ACCOUNT),"secret":SECRET,"event_id":"synthetic-vk",
                "object":{"message":{"peer_id":23456,"date":epoch,"text":"Synthetic VK"}}}
    if provider=="whatsapp":
        value={"metadata":{"phone_number_id":ACCOUNT}}
        if outcome:
            value["statuses"]=[{"id":"wamid.synthetic","status":outcome,"recipient_user_id":"US.12345"}]
        else:
            value["messages"]=[{"id":"wamid.inbound-synthetic","from_user_id":"US.12345","timestamp":str(epoch),"type":"text","text":{"body":"Synthetic Whatsapp"}}]
        return {"object":"whatsapp_business_account","entry":[{"changes":[{"field":"messages","value":value}]}]}
    return {"object":"instagram" if provider=="instagram" else "page","entry":[{"id":ACCOUNT,"messaging":[
        {"sender":{"id":"23456"},"recipient":{"id":ACCOUNT},"timestamp":epoch*1000,"message":{"mid":f"{provider}.synthetic","text":f"Synthetic {provider}"}}
    ]}]}


@override_settings(COMM_CHANNELS_FERNET_KEY=Fernet.generate_key().decode(),COMMUNICATIONS_OUTBOUND_ENABLED=False)
class OfficialChannelsTests(TestCase):
    def setUp(self):
        U=get_user_model()
        owner=U.objects.create_user(username="c-owner@example.invalid",password="fixture-only")
        foreign=U.objects.create_user(username="c-other@example.invalid",password="fixture-only")
        self.company=m.Company.objects.create(name="Synthetic channels")
        other=m.Company.objects.create(name="Other synthetic company")
        m.Membership.objects.create(company=self.company,user=owner,role="owner")
        m.Membership.objects.create(company=other,user=foreign,role="owner")
        self.client=APIClient()
        self.client.credentials(HTTP_AUTHORIZATION="Bearer "+issue_session(owner,True))
        self.foreign=APIClient()
        self.foreign.credentials(HTTP_AUTHORIZATION="Bearer "+issue_session(foreign,True))
        self.public=APIClient()

    def setup_channel(self,provider):
        token=f"{ACCOUNT}:synthetic_bot_token_private" if provider=="telegram" else "synthetic_provider_access_token"
        r=self.client.put(BASE+provider+"/",{"accountId":ACCOUNT,"token":token,"verificationSecret":SECRET,
            "signingSecret":SIGNING,"confirmationCode":"fixture-challenge"},format="json")
        self.assertEqual(r.status_code,200,r.data)
        self.assertNotIn(token,json.dumps(r.data,default=str))
        return r.data["webhookPath"]

    def hook(self,provider,path,payload):
        body=json.dumps(payload).encode()
        if provider=="telegram": headers={"HTTP_X_TELEGRAM_BOT_API_SECRET_TOKEN":SECRET}
        else: headers={"HTTP_X_HUB_SIGNATURE_256":"sha256="+hmac.new(SIGNING.encode(),body,hashlib.sha256).hexdigest()}
        return self.public.post(path,body,content_type="application/json",**headers)

    def test_signed_inbound_challenge_and_replay_for_all_five(self):
        with patch("core.communications.channels.get_media") as transport:
            for provider in PROVIDERS:
                with self.subTest(provider=provider):
                    target=self.setup_channel(provider)
                    if provider in {"whatsapp","instagram","facebook"}:
                        challenge=self.public.get(target,{"hub.mode":"subscribe","hub.verify_token":SECRET,"hub.challenge":"fixture-challenge"})
                        self.assertEqual(challenge.content,b"fixture-challenge")
                    if provider=="vk":
                        confirm=self.hook(provider,target,{"type":"confirmation","group_id":int(ACCOUNT),"secret":SECRET})
                        self.assertEqual(confirm.content,b"fixture-challenge")
                    self.assertNotEqual(self.client.get(BASE+provider+"/").data["status"],"verified_inbound")
                    payload=fixture(provider)
                    self.assertEqual(self.hook(provider,target,payload).status_code,200)
                    self.assertEqual(self.hook(provider,target,payload).status_code,200)
                    status=self.client.get(BASE+provider+"/").data
                    self.assertEqual(status["status"],"verified_inbound")
                    self.assertFalse(status["outboundEnabled"])
                    self.assertEqual(self.foreign.get(BASE+provider+"/").data["status"],"disconnected")
            transport.assert_not_called()
        set_tenant(self.company.pk)
        self.assertEqual(m.Message.objects.filter(company=self.company,direction="in").count(),5)

    def test_settings_encrypted_disconnect_invalidates_callback(self):
        path=self.setup_channel("telegram")
        set_tenant(self.company.pk)
        binding=ChannelBinding.objects.get(company=self.company)
        self.assertNotIn(b"synthetic_bot_token_private",bytes(binding.credentials))
        self.assertNotIn(SECRET.encode(),bytes(binding.credentials))
        self.assertEqual(self.public.post(path,json.dumps(fixture("telegram")),content_type="application/json").status_code,404)
        self.assertEqual(self.client.delete(BASE+"telegram/").status_code,204)
        self.assertEqual(self.hook("telegram",path,fixture("telegram")).status_code,404)

    @override_settings(COMMUNICATIONS_OUTBOUND_ENABLED=True,COMM_CHANNELS_OFFICIAL_PROVIDERS="whatsapp")
    def test_accepted_result_needs_provider_receipt_and_expired_window_stays_closed(self):
        path=self.setup_channel("whatsapp")
        self.assertEqual(self.hook("whatsapp",path,fixture("whatsapp")).status_code,200)
        set_tenant(self.company.pk)
        conv=m.Conversation.objects.get(company=self.company,channel="whatsapp")
        outbound=m.Message.objects.create(company=self.company,conversation=conv,direction="out",author="operator",body="Fixture reply")
        job=enqueue(self.company.pk,"inbox.provider_reply","example-test",{"message_id":str(outbound.pk)})
        with patch("core.communications.channels.official_send",return_value=Outcome.accepted("provider_accepted","wamid.synthetic")) as send:
            result=dispatch_inbox_message(job,outbound,[])
            self.assertEqual(result.status,"accepted")
            self.assertEqual(send.call_args.args[2],"US.12345")
            job.status="accepted"
            job.provider_ref=result.provider_ref
            job.save()
            self.assertEqual(self.hook("whatsapp",path,fixture("whatsapp",outcome="delivered")).status_code,200)
            self.assertEqual(self.hook("whatsapp",path,fixture("whatsapp",outcome="delivered")).status_code,200)
            set_tenant(self.company.pk)
            self.assertEqual(DeliveryJob.objects.get(pk=job.pk).status,"delivered")
            conv.dialog_state={"official_inbound_at":(timezone.now()-timedelta(days=2)).isoformat()}
            conv.save(update_fields=["dialog_state"])
            outbound.conversation=conv
            self.assertEqual(dispatch_inbox_message(job,outbound,[]).detail,"provider_window_closed")
            send.assert_called_once()

    @override_settings(COMMUNICATIONS_OUTBOUND_ENABLED=True,COMM_CHANNELS_OFFICIAL_PROVIDERS="telegram")
    def test_signed_attachment_becomes_private_inbox_file_and_replay_does_not_fetch_again(self):
        import io
        from PIL import Image
        path=self.setup_channel("telegram")
        content=io.BytesIO()
        Image.new("RGB",(2,2),"blue").save(content,"PNG")
        payload=fixture("telegram")
        payload["message"].pop("text")
        payload["message"]["document"]={"file_id":"synthetic-img-file","file_size":len(content.getvalue()),"file_name":"Example.png"}
        with patch("core.communications.channels.get_media",return_value={"name":"Example.png","media_type":"image/png","content":content.getvalue()}) as media:
            self.assertEqual(self.hook("telegram",path,payload).status_code,200)
            self.assertEqual(self.hook("telegram",path,payload).status_code,200)
            media.assert_called_once()
        set_tenant(self.company.pk)
        rows=InboxFile.objects.filter(company=self.company)
        self.assertEqual(rows.count(),1)
        self.assertEqual(rows.first().media_type,"image/png")

    def test_vk_official_file_flow_uses_fixed_message_identity(self):
        results=[
            {"response":{"upload_url":"https://messages-upload.userapi.com/upload.php"}},
            {"response":{"type":"doc","doc":{"id":123,"owner_id":-23456}}},
            {"response":456},
        ]
        job=SimpleNamespace(pk=uuid4())
        with patch("core.communications.channels_transport.json_call",side_effect=results) as client, patch(
            "core.communications.channels_transport.media_post",return_value={"file":"temporary_fixture"}
        ) as upload:
            outcome=official_send("vk",ACCOUNT,"23456","Synthetic",("file.txt","text/plain",b"fixture"),"fixture-token",job)
        self.assertEqual(outcome.status,"accepted")
        upload.assert_called_once()
        request=client.call_args.kwargs["raw"].decode()
        self.assertIn("attachment=doc-23456_123",request)
        self.assertIn("random_id=",request)

    def test_all_official_send_adapters_use_own_api_and_acknowledge_only(self):
        shaped={"telegram":{"ok":True,"result":{"message_id":42}},"whatsapp":{"messages":[{"id":"wamid.synthetic"}]},
                "vk":{"response":42},"instagram":{"message_id":"ig.synthetic"},"facebook":{"message_id":"fb.synthetic"}}
        job=SimpleNamespace(pk=uuid4())
        for provider in PROVIDERS:
            with self.subTest(provider=provider), patch("core.communications.channels_transport.json_call",return_value=shaped[provider]) as client:
                result=official_send(provider,ACCOUNT,"23456","Synthetic",None,"fixture-only-token",job)
                self.assertEqual(result.status,"accepted")
                self.assertTrue(client.call_args.args[0].startswith("https://"))
