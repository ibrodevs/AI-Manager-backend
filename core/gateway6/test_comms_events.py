from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied

from core import models as m
from core.communications import inbox
from core.communications.delivery import Outcome, enqueue, transition
from core.communications.delivery_worker import tick
from core.communications.models_delivery import DeliveryJob
from core.middleware import set_tenant
from .event_models import GatewayEvent
from .events import EVENTS, emit, event_context, call_lifecycle
from .ops_comms import OPERATIONS
from .types import Context


@override_settings(COMMUNICATIONS_OUTBOUND_ENABLED=False)
class CommsGatewayTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        User = get_user_model()
        cls.owner = User.objects.create_user("stage6-comms-owner@example.invalid")
        cls.operator = User.objects.create_user("stage6-comms-operator@example.invalid")
        cls.company = m.Company(name="Synthetic comms", status="active")
        set_tenant(cls.company.pk)
        cls.company.save()
        cls.membership = m.Membership.objects.create(company=cls.company,user=cls.owner,role="owner")
        m.Membership.objects.create(company=cls.company,user=cls.operator,role="staff")
        contact = m.Contact.objects.create(company=cls.company,name="Synthetic contact")
        cls.conv = m.Conversation.objects.create(company=cls.company,contact=contact)
        cls.session = uuid4()

    def setUp(self):
        set_tenant(self.company.pk)

    def operation(self, name, **data):
        op = OPERATIONS[name]
        parsed = op.input_serializer(data=data)
        parsed.is_valid(raise_exception=True)
        c = Context(self.company,self.owner,self.membership,self.conv,self.session,timezone.now())
        with transaction.atomic(), event_context(self.session,self.conv.pk):
            result = op.handler(c,parsed.validated_data)
        return result

    def test_metadata_artifacts_stay_local_and_operator_controls_dialog(self):
        self._metadata_artifacts_stay_local_and_operator_controls_dialog()

    def _metadata_artifacts_stay_local_and_operator_controls_dialog(self):
        msg = self.operation("save_message",body="Synthetic outbound artifact")
        self.assertFalse(msg["externalDelivery"])
        self.assertEqual(msg["state"],"saved_local")
        self.assertFalse(inbox.visitor_messages(self.company.pk,self.conv.pk).filter(pk=msg["objectId"]).exists())
        saved = self.operation("save_call",direction="incoming",durationSeconds=27)
        self.assertFalse(m.Call.objects.filter(company=self.company,conversation=self.conv).exists())
        self.assertEqual(self.operation("save_call",direction="incoming",durationSeconds=27),saved)
        self.assertEqual(self.operation("transfer_to_operator")["assigneeId"],self.owner.pk)
        self.operation("save_transcript",messageId=msg["objectId"],text="Synthetic transcript")
        self.operation("save_summary",callId=saved["objectId"],text="Synthetic abstract")
        with self.assertRaises(NotFound):
            self.operation("save_transcript",messageId=uuid4(),text="Synthetic other")
        self.assertEqual(self.operation("send_notification",channel="sms")["state"],"external_unavailable")
        local = self.operation("send_notification",channel="in_app")
        self.assertEqual(local["state"],"queued")
        self.assertEqual(local,self.operation("send_notification",channel="in_app"))
        self.assertEqual(self.operation("finish_conversation")["state"],"closed")
        self.assertEqual(m.Message.objects.get(pk=msg["objectId"]).transcript,"Synthetic transcript")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.dialog_state["gateway6_synthetic_call"]["summary"],"Synthetic abstract")
        self.assertTrue(GatewayEvent.objects.filter(company=self.company,kind="conversation.handover",
                                                   correlation_id=self.session,object_id=self.conv.pk).exists())
        self.assertTrue(GatewayEvent.objects.filter(company=self.company,kind="conversation.ended",
                                                   correlation_id=self.session,object_id=self.conv.pk).exists())
        self.assertFalse(GatewayEvent.objects.filter(company=self.company,kind="message.sent",object_id=msg["objectId"]).exists())
        self.assertFalse(DeliveryJob.objects.filter(company=self.company,kind="inbox.provider_reply").exists())
        self.assertEqual(tick(restrict_company=self.company.pk,budget=35)["failed"],0)
        self.assertTrue(GatewayEvent.objects.filter(company=self.company,kind="notification.sent",
                                                   correlation_id=self.session,processed_at__isnull=False).exists())

    def test_callback_dedup_and_existing_other_operator_protected(self):
        first = self.operation("request_callback")
        other = self.operation("request_callback")
        self.assertEqual(first,other)
        self.assertEqual(m.Lead.objects.filter(company=self.company,source="chat",source_id=self.conv.pk,
                                               type="callback").count(),1)
        self.assertTrue(GatewayEvent.objects.filter(company=self.company,kind="lead.created",
                                                   object_id=first["objectId"]).exists())
        self.operation("transfer_to_operator",assigneeId=self.operator.pk)
        with self.assertRaises(PermissionDenied):
            self.operation("finish_conversation")
        with self.assertRaises(PermissionDenied):
            self.operation("transfer_to_operator")
        self.conv.refresh_from_db()
        self.assertEqual(self.conv.assignee_id,self.operator.pk)

    def test_stable_events_worker_and_unknown_receipt_not_replayed(self):
        kind = "integration.failed"
        obj = uuid4()
        with event_context(self.session,self.conv.pk):
            first = emit(self.company.pk,kind,obj,key="fixture:update")
            again = emit(self.company.pk,kind,obj,key="fixture:update")
        self.assertEqual(first.pk,again.pk)
        self.assertEqual(first.schema_version,1)
        self.assertEqual(first.conversation_id,self.conv.pk)
        self.assertEqual(first.correlation_id,self.session)
        self.assertEqual(len(EVENTS),21)
        self.assertEqual(DeliveryJob.objects.filter(company=self.company,
            idempotency_key=f"gateway6:event:{first.pk}").count(),1)
        aborted = uuid4()
        with self.assertRaises(RuntimeError), transaction.atomic():
            emit(self.company.pk,kind,aborted,key="fixture:rollback")
            raise RuntimeError("rollback fixture")
        self.assertFalse(GatewayEvent.objects.filter(company=self.company,object_id=aborted).exists())
        unknown = enqueue(self.company.pk,"inbox.provider_reply","fixture:unknown",{"message_id":str(uuid4())})
        transition(unknown,Outcome.unknown("ack_unknown"))
        tick(restrict_company=self.company.pk,budget=30)
        unknown.refresh_from_db()
        first.refresh_from_db()
        self.assertEqual((unknown.status,unknown.attempts),("unknown",0))
        self.assertTrue(GatewayEvent.objects.filter(company=self.company,kind="integration.failed",object_id=unknown.pk).exists())
        self.assertIsNotNone(first.processed_at)

    def test_inbox_and_phone_emit_only_persisted_lifecycle(self):
        self._inbox_and_phone_emit_only_persisted_lifecycle()

    def _inbox_and_phone_emit_only_persisted_lifecycle(self):
        thread,msg,_ = inbox.ingest(self.company.pk,"widget","s6-demo-thread","s6-input-id","Synthetic message")
        self.assertTrue(GatewayEvent.objects.filter(company=self.company,kind="message.received",object_id=msg.pk).exists())
        call = m.Call.objects.create(company=self.company,conversation=thread,caller="",state="received")
        call.connected_at = timezone.now()
        call.state = "active"
        call.save(update_fields=["connected_at","state"])
        call.state = "ended"
        call.ended_at = timezone.now()+timedelta(seconds=5)
        call.save(update_fields=["state","ended_at"])
        call_lifecycle(call,transferred=True,transfer_key=uuid4())
        found = set(GatewayEvent.objects.filter(company=self.company,object_id=call.pk).values_list("kind",flat=True))
        self.assertEqual(found,{"call.started","call.answered","call.ended","call.transferred"})

    def test_calendar_knowledge_configuration_and_crm_source_hooks(self):
        self._calendar_knowledge_configuration_and_crm_source_hooks()

    def _calendar_knowledge_configuration_and_crm_source_hooks(self):
        from types import SimpleNamespace
        from core import services as svc
        from core.business_calendar import booking_snapshot, trace
        from core.business_knowledge import save_entry
        c = SimpleNamespace(company=self.company,user=self.owner,member=self.membership,META={})
        with event_context(self.session,self.conv.pk):
            resource = m.Resource.objects.create(company=self.company,name="Synthetic staff")
            now = timezone.now()+timedelta(days=1)
            row = m.Appointment.objects.create(company=self.company,resource=resource,starts_at=now,
                                                ends_at=now+timedelta(minutes=20))
            trace(c,"created",row)
            before = booking_snapshot(row)
            row.starts_at += timedelta(hours=1)
            row.ends_at += timedelta(hours=1)
            row.save(update_fields=["starts_at","ends_at"])
            trace(c,"moved",row,before)
            before = booking_snapshot(row)
            row.status = "cancelled"
            row.save(update_fields=["status"])
            trace(c,"cancelled",row,before)
            entry = save_entry(c,{"kind":"document","title":"Synthetic KB","body":"Synthetic text"})
            old = m.Questionnaire.objects.create(company=self.company,version=1,status="archived",fields={},
                                                   snapshot={"fields":{}},completeness=0)
            version = svc.publish(c,rollback=old.version)
            published = m.Questionnaire.objects.get(company=self.company,version=version,status="published")
            config = m.AssistantConfigurationVersion.objects.create(company=self.company,version=4,configuration={"mode":"off"})
            lead = svc.new_lead(c,{"title":"synthetic lead","type":"booking"})
            svc.update_lead(c,lead.pk,{"title":"renamed synthetic lead"})
        own = GatewayEvent.objects.filter(company=self.company,correlation_id=self.session)
        self.assertEqual(set(own.filter(object_id=row.pk).values_list("kind",flat=True)),
            {"booking.created","booking.rescheduled","booking.cancelled","slot.released"})
        self.assertEqual(own.filter(object_id=row.pk,kind="slot.released").count(),2)
        self.assertTrue(own.filter(object_id=entry.pk,kind="knowledge.updated").exists())
        self.assertTrue(own.filter(object_id=published.pk,kind="knowledge.published").exists())
        self.assertTrue(own.filter(object_id=config.pk,kind="assistant.config_updated").exists())
        self.assertTrue(own.filter(object_id=lead.pk,kind="lead.updated").exists())

    def test_widget_ack_is_actual_sent_and_missed_is_classified(self):
        self._widget_ack_is_actual_sent_and_missed_is_classified()

    def _widget_ack_is_actual_sent_and_missed_is_classified(self):
        from types import SimpleNamespace
        c = SimpleNamespace(company=self.company,user=self.owner,member=self.membership,META={})
        conversation,_,_ = inbox.ingest(self.company.pk,"widget","s6-receipt-thread","s6-receipt-input","Synthetic incoming")
        msg,_ = inbox.staff_reply(c,conversation,"s6-receipt-output","Synthetic operator reply")
        target = GatewayEvent.objects.filter(company=self.company,object_id=msg.pk,kind="message.sent")
        self.assertFalse(target.exists())
        self.assertEqual(inbox.widget_ack(self.company.pk,conversation.pk,[msg.pk]),1)
        self.assertEqual(inbox.widget_ack(self.company.pk,conversation.pk,[msg.pk]),0)
        self.assertEqual(target.count(),1)
        call = m.Call.objects.create(company=self.company,conversation=conversation,caller="",state="received")
        call.state, call.outcome, call.ended_at = "failed", "missed", timezone.now()
        call.save(update_fields=["state","outcome","ended_at"])
        self.assertTrue(GatewayEvent.objects.filter(company=self.company,object_id=call.pk,kind="call.missed").exists())

    def test_all_21_event_types_reach_the_same_internal_consumer(self):
        """Exercise producers, not a registry loop calling emit() on their behalf."""
        expected = {
            "call.started", "call.answered", "call.ended", "call.missed", "call.transferred",
            "message.received", "message.sent", "conversation.started", "conversation.ended",
            "conversation.handover", "lead.created", "lead.updated", "booking.created",
            "booking.cancelled", "booking.rescheduled", "slot.released", "knowledge.updated",
            "knowledge.published", "assistant.config_updated", "notification.sent", "integration.failed",
        }
        self._metadata_artifacts_stay_local_and_operator_controls_dialog()
        self._inbox_and_phone_emit_only_persisted_lifecycle()
        self._calendar_knowledge_configuration_and_crm_source_hooks()
        self._widget_ack_is_actual_sent_and_missed_is_classified()
        # A synthetic uncertain receipt. Do not call a provider or retry the delivery.
        unknown = enqueue(self.company.pk, "inbox.provider_reply", "fixture:unknown-all",
                          {"message_id": str(uuid4())})
        transition(unknown, Outcome.unknown("ack_unknown"))
        self.assertEqual(tick(restrict_company=self.company.pk, budget=250)["failed"], 0)
        unknown.refresh_from_db()
        self.assertEqual((unknown.status, unknown.attempts), ("unknown", 0))
        events = GatewayEvent.objects.filter(company=self.company)
        self.assertEqual(EVENTS, expected)
        self.assertEqual(set(events.values_list("kind", flat=True)), expected)
        self.assertFalse(events.exclude(schema_version=1).exists())
        self.assertFalse(events.filter(processed_at=None).exists())
