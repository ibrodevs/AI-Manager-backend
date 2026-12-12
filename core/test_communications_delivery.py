from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .communications.delivery import HANDLERS, Outcome, RetryableDelivery, enqueue, load_handlers, process_next, record_receipt
from .communications.delivery_worker import tick
from .communications.models_delivery import DeliveryJob, DeliveryTransition
from .communications.notifications import publish_notification
from .middleware import set_tenant


ROOT="/api/v1/communications/"


class DeliveryTests(TestCase):
    def setUp(self):
        cache.clear()
        load_handlers()
        self.one=m.Company.objects.create(name="Test receiving company")
        self.two=m.Company.objects.create(name="Synthetic neighbor")

    def tearDown(self):
        cache.clear()

    def queue(self,c,kind="test.retry",key="fixture",payload=None):
        set_tenant(c.pk)
        return enqueue(c.pk,kind,key,payload or {})

    def user(self,c,label,role):
        set_tenant(c.pk)
        actor=get_user_model().objects.create_user(f"{label}@example.invalid",email=f"{label}@example.invalid")
        m.Membership.objects.create(company=c,user=actor,role=role)
        return actor

    def auth(self,c,user):
        client=APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_session(user,True)}",HTTP_X_COMPANY_ID=str(c.pk))
        return client

    def test_tenant_idempotency_timing_and_retry_budget(self):
        a=self.queue(self.one)
        self.assertEqual(self.queue(self.one).pk,a.pk)
        self.assertNotEqual(self.queue(self.two).pk,a.pk)
        traces=[]
        def try_again(row):
            traces.append(row.pk)
            raise RetryableDelivery("synthetic_provider_busy")
        with patch.dict(HANDLERS,{"test.retry":(try_again,False)}):
            for n in range(1,6):
                self.assertTrue(process_next(self.one.pk))
                a.refresh_from_db()
                self.assertEqual(a.attempts,n)
                self.assertEqual(a.status,"retrying" if n<5 else "dead")
                self.assertFalse(process_next(self.one.pk))
                DeliveryJob.objects.filter(pk=a.pk,company=self.one).update(available_at=timezone.now()-timedelta(seconds=1))
        self.assertEqual(traces,[a.pk]*5)
        self.assertEqual(DeliveryTransition.objects.filter(job=a).count(),11)

    @override_settings(COMMUNICATIONS_OUTBOUND_ENABLED=False)
    def test_unconfigured_and_unknown_are_not_delivered(self):
        unknown=self.queue(self.one,"test.unknown","first")
        ext=self.queue(self.one,"test.remote","second")
        def no_evidence(_): return Outcome.delivered("synthetic_result_without_reference")
        def never_send(_): self.fail("External adapters must not run by default")
        with patch.dict(HANDLERS,{"test.unknown":(no_evidence,False),"test.remote":(never_send,True)}):
            for _ in range(2): self.assertTrue(process_next(self.one.pk))
        unknown.refresh_from_db();ext.refresh_from_db()
        self.assertEqual(unknown.status,"unknown")
        self.assertEqual(ext.status,"blocked")
        self.assertEqual(ext.attempts,0)

    def test_status_only_becomes_delivered_from_separate_receipt(self):
        a=self.queue(self.one,"test.accepted")
        with patch.dict(HANDLERS,{"test.accepted":(lambda row:Outcome.accepted(provider_ref="synthetic-accepted"),False)}):
            self.assertTrue(process_next(self.one.pk))
        a.refresh_from_db()
        self.assertEqual(a.status,"accepted")
        self.assertIsNone(record_receipt(self.two.pk,a.pk,"delivered",provider_ref="synthetic-accepted"))
        self.assertEqual(record_receipt(self.one.pk,a.pk,"delivered",provider_ref="synthetic-accepted").status,"delivered")
        record_receipt(self.one.pk,a.pk,"delivered",provider_ref="synthetic-accepted")
        self.assertEqual(DeliveryTransition.objects.filter(job=a,status="delivered").count(),1)

    def test_notification_preferences_and_rule_control_actual_feed_and_history(self):
        owner=self.user(self.one,"owner","owner")
        assigned=self.user(self.one,"assigned","staff")
        another=self.user(self.two,"neighbor","admin")
        self.user(self.one,"peer","staff")
        a,b,c=(self.auth(self.one,owner),self.auth(self.one,assigned),self.auth(self.two,another))
        event="lead.new"
        prefs=ROOT+"notifications/preferences/"
        rules=ROOT+"notifications/rules/"
        opts={"event":event,"title":"Тестовая внутренняя заявка","body":"Новый объект без ПД.",
              "enabled":True,"roles":[],"recipients":[assigned.pk],"channels":["in_app","sms"]}
        self.assertEqual(b.put(rules,opts,format="json").status_code,403)
        self.assertEqual(a.put(rules,{**opts,"recipients":[another.pk]},format="json").status_code,400)
        self.assertEqual(a.put(rules,opts,format="json").status_code,200)
        self.assertEqual(b.put(prefs,{"event":event,"channels":["in_app","sms"]},format="json").status_code,200)
        set_tenant(self.one.pk)
        lead=m.Lead.objects.create(company=self.one,number=9,title="Synthetic",type="other")
        original=publish_notification(self.one.pk,event,f"lead:{lead.pk}:new",entity_id=lead.pk)
        self.assertEqual(DeliveryJob.objects.filter(company=self.one,kind="notification.fanout").count(),1)
        self.assertEqual(original.payload["entity"],str(lead.pk))
        self.assertEqual(tick(self.one.pk)["failed"],0)
        feed=b.get(ROOT+"notifications/").data
        self.assertEqual(len(feed),1)
        self.assertEqual(feed[0]["title"],opts["title"])
        self.assertEqual(a.get(ROOT+"notifications/").data,[])
        self.assertEqual(c.get(ROOT+"notifications/").data,[])
        hist=b.get(ROOT+"notifications/history/").data
        self.assertEqual({h["channel"]:h["status"] for h in hist},{"sms":"blocked","in_app":"saved"})
        self.assertEqual(b.patch(ROOT+"notifications/",{"ids":[str(feed[0]["id"])]},format="json").status_code,204)
        self.assertTrue(b.get(ROOT+"notifications/").data[0]["readAt"])
        self.assertEqual(b.put(prefs,{"event":event,"channels":[]},format="json").status_code,200)
        set_tenant(self.one.pk)
        m.Lead.objects.create(company=self.one,number=10,title="Synthetic opt-out",type="other")
        self.assertEqual(tick(self.one.pk)["failed"],0)
        self.assertEqual(len(b.get(ROOT+"notifications/").data),1)

    def test_preexisting_expired_lease_becomes_unknown_without_retry(self):
        job=self.queue(self.one,"test.expired")
        DeliveryJob.objects.filter(company=self.one,pk=job.pk).update(status="processing",attempts=1,lease_until=timezone.now()-timedelta(seconds=1))
        self.assertFalse(process_next(self.one.pk))
        job.refresh_from_db()
        self.assertEqual((job.status,job.attempts),("unknown",1))

    def test_domain_events_are_durable_and_stale_reminders_are_suppressed(self):
        company=self.one
        owner=self.user(company,"domain-owner","owner")
        staff=self.user(company,"domain-staff","staff")
        now=timezone.now()
        m.Subscription.objects.create(company=company,period_start=now-timedelta(hours=1),period_end=now+timedelta(hours=6),minutes_total=1)
        m.Call.objects.create(company=company,caller="+12025550177",state="ended",end_reason="no_answer",ended_at=now,billed_seconds=60)
        conv=m.Conversation.objects.create(company=company,channel="widget",state="operator")
        m.Message.objects.create(company=company,conversation=conv,direction="in",author="client",body="Synthetic private text")
        lead=m.Lead.objects.create(company=company,number=1,title="Synthetic",type="other")
        lead.assignee=staff;lead.save(update_fields=["assignee"])
        resource=m.Resource.objects.create(company=company,name="Synthetic room")
        event=m.Appointment.objects.create(company=company,resource=resource,starts_at=now+timedelta(hours=2),ends_at=now+timedelta(hours=2,minutes=15))
        event.starts_at+=timedelta(hours=1);event.ends_at+=timedelta(hours=1);event.save(update_fields=["starts_at","ends_at"])
        event.status="cancelled";event.save(update_fields=["status"])
        m.ClinicEvent.objects.create(company=company,kind="ticket.opened",occurred_at=now)
        m.Moderation.objects.create(company=company,status="queued")
        m.Integration.objects.create(company=company,key="synthetic",status="error")
        company.status="moderation";company.save(update_fields=["status"])
        DeliveryJob.objects.filter(company=company,kind="notification.fanout",payload__event="appointment.reminder").update(available_at=now)
        self.assertEqual(tick(company.pk)["failed"],0)
        expected=set(("lead.new","call.new","call.missed","message.new","staff.assigned","appointment.created",
            "appointment.moved","appointment.cancelled","appointment.reminder","ticket.released","moderation.status",
            "integration.error","limit.reached","system"))
        jobs=DeliveryJob.objects.filter(company=company,kind="notification.fanout")
        self.assertEqual(set(jobs.values_list("payload__event",flat=True)),expected)
        self.assertEqual(jobs.filter(payload__event="appointment.reminder",status="suppressed").count(),2)
        self.assertNotIn("Synthetic private text",str(list(jobs.values_list("payload",flat=True))))
        self.assertEqual(m.Notification.objects.filter(company=company,user=staff,kind="staff.assigned").count(),1)
        self.assertEqual(m.Notification.objects.filter(company=company,user=owner,kind="limit.reached").count(),1)

    def test_domain_signals_do_not_grant_a_tenant_context(self):
        from django.db import connection

        if connection.vendor != "postgresql":
            self.skipTest("Transaction-local scope is PostgreSQL-specific.")
        with connection.cursor() as cursor:
            cursor.execute("SELECT set_config('app.company_id','',true)")
        m.Call.objects.create(company=self.two,caller="+12025550186",state="received")
        with connection.cursor() as cursor:
            cursor.execute("SELECT NULLIF(current_setting('app.company_id', true), '')")
            self.assertIsNone(cursor.fetchone()[0])
        self.assertFalse(DeliveryJob.objects.filter(company=self.two).exists())
        set_tenant(self.one.pk)
        m.Call.objects.create(company=self.one,caller="+12025550187",state="received")
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting('app.company_id', true)")
            self.assertEqual(cursor.fetchone()[0],str(self.one.pk))
        self.assertTrue(DeliveryJob.objects.filter(company=self.one,payload__event="call.new").exists())
