"""Admission and failover on disposable telephone fixtures, no PBX or outbound traffic."""
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from core import models as m
from core.middleware import set_tenant
from core.platform5.plans_models import CompanyPlanAccess, PlanDefinition, PlanVersion
from core.telephony import expire_stale_calls

from .models_phone import PhoneCallback, PhoneLeg, PhonePolicy
from .phone import receive_event, receive_route, recover_human_timeouts


@patch.dict("os.environ", {"STAGE4_PHONE_DEMO_TENANT": ""})
class QueueRecoveryTests(TestCase):
    def setUp(self):
        self.company = m.Company.objects.create(name="Synthetic phone queue", status="active")
        set_tenant(self.company.pk)
        self.a = self.line("+12025550139")
        self.b = self.line("+12025550140")

    def line(self, e164):
        number = m.PhoneNumber.objects.create(company=self.company, e164=e164, lines=1)
        PhonePolicy.objects.create(company=self.company, number=number, mode="ivr", asset_ref="menu")
        return number

    def plan(self, *, minutes=20):
        version = PlanVersion.objects.create(
            plan=PlanDefinition.objects.create(code="queue-test"), version=1, label="Учебный",
            limits={"features": ["phone"], "channels": ["phone"], "minutes": minutes, "lines": 1})
        now = timezone.now()
        return CompanyPlanAccess.objects.create(
            company=self.company, version=version, active=True,
            starts_at=now - timedelta(days=1), ends_at=now + timedelta(days=1))

    def route(self, line, external_id):
        return receive_route(
            {"numberId": line.pk, "externalId": external_id, "pool": "work",
             "direction": "inbound", "caller": "+12025550141"},
            source="synthetic", tenant=self.company)

    def finish(self, line, external_id):
        return receive_event(
            {"numberId": line.pk, "externalId": external_id, "pool": "work",
             "sequence": 1, "eventId": "completed-" + external_id, "event": "completed"},
            source="synthetic", tenant=self.company)

    def expire(self, row):
        m.Call.objects.filter(pk=row["id"]).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(expire_stale_calls(), 1)

    def test_worker_promotes_live_waiter_once_when_the_assigned_gateway_times_out(self):
        first = self.route(self.a, "first")
        waiting = self.route(self.a, "second")
        self.assertEqual(waiting["dispatch"], "queued")
        self.expire(first)
        self.assertEqual(recover_human_timeouts(self.company.pk), 1)
        self.assertEqual(recover_human_timeouts(self.company.pk), 0)
        self.assertEqual(PhoneLeg.objects.get(call_id=waiting["id"]).route_state, "assigned")
        self.assertEqual(PhoneCallback.objects.filter(company=self.company).count(), 1)
        self.assertEqual(self.route(self.a, "second")["dispatch"], "assigned")

    def test_a_global_plan_slot_goes_to_oldest_eligible_number_in_same_pool(self):
        self.plan()
        self.assertEqual(self.route(self.a, "first")["dispatch"], "assigned")
        self.assertEqual(self.route(self.b, "second")["dispatch"], "queued")
        self.assertEqual(self.route(self.a, "third")["dispatch"], "queued")
        self.finish(self.a, "first")
        self.assertEqual(self.route(self.b, "second")["dispatch"], "assigned")
        self.assertEqual(self.route(self.a, "third")["dispatch"], "queued")
        self.finish(self.b, "second")
        self.assertEqual(self.route(self.a, "third")["dispatch"], "assigned")

    def test_a_waiter_past_lease_is_never_promoted(self):
        self.route(self.a, "first")
        expired = self.route(self.a, "gone")
        live = self.route(self.a, "live")
        m.Call.objects.filter(pk=expired["id"]).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        self.finish(self.a, "first")
        self.assertEqual(PhoneLeg.objects.get(call_id=live["id"]).route_state, "assigned")
        self.assertEqual(PhoneLeg.objects.get(call_id=expired["id"]).route_state, "queued")
        self.assertEqual(expire_stale_calls(), 1)
        self.assertEqual(recover_human_timeouts(self.company.pk), 1)
        self.assertEqual(PhoneLeg.objects.get(call_id=expired["id"]).route_state, "finished")
        self.assertEqual(self.route(self.a, "live")["dispatch"], "assigned")

    def test_does_not_steal_another_number_capacity_or_skip_a_changed_plan(self):
        self.route(self.a, "first")
        self.route(self.b, "second")
        self.route(self.a, "third")
        self.route(self.b, "fourth")
        self.finish(self.b, "second")
        self.assertEqual(self.route(self.a, "third")["dispatch"], "queued")
        self.assertEqual(self.route(self.b, "fourth")["dispatch"], "assigned")
        access = self.plan()
        access.active = False
        access.save(update_fields=["active"])
        self.finish(self.a, "first")
        self.assertEqual(self.route(self.a, "third")["dispatch"], "queued")

    def test_minutes_consumed_by_the_finishing_call_are_respected(self):
        self.plan(minutes=1)
        current = self.route(self.a, "first")
        waiting = self.route(self.b, "second")
        start = timezone.now() - timedelta(seconds=65)
        m.Call.objects.filter(pk=current["id"]).update(started_at=start, connected_at=start)
        self.finish(self.a, "first")
        self.assertEqual(PhoneLeg.objects.get(call_id=waiting["id"]).route_state, "queued")

    def test_disabled_operator_is_not_reassigned_from_the_queue(self):
        agent = get_user_model().objects.create_user(username="former-agent@example.invalid")
        membership = m.Membership.objects.create(company=self.company, user=agent, role="staff")
        PhonePolicy.objects.filter(number=self.a).update(operator=agent, mode="operator")
        self.route(self.a, "first")
        waiting = self.route(self.a, "second")
        membership.disabled_at = timezone.now()
        membership.save(update_fields=["disabled_at"])
        self.finish(self.a, "first")
        self.assertEqual(PhoneLeg.objects.get(call_id=waiting["id"]).route_state, "queued")
        self.assertEqual(self.route(self.a, "third")["dispatch"], "callback")

    def test_plan_capacity_change_is_seen_by_worker_without_any_phone_event(self):
        limit = self.plan()
        self.route(self.a, "first")
        waiting = self.route(self.b, "second")
        self.assertEqual(waiting["dispatch"], "queued")
        limit.version = PlanVersion.objects.create(
            plan=limit.version.plan, version=2, label="Две учебные линии",
            limits={"features": ["phone"], "channels": ["phone"], "minutes": 20, "lines": 2})
        limit.save(update_fields=["version"])
        recover_human_timeouts(self.company.pk)
        self.assertEqual(PhoneLeg.objects.get(call_id=waiting["id"]).route_state, "assigned")

    def test_new_arrival_cannot_overtake_waiter_between_sweep_and_worker_recovery(self):
        first = self.route(self.a, "first")
        waiting = self.route(self.a, "second")
        self.expire(first)
        newest = self.route(self.a, "third")
        self.assertEqual(newest["dispatch"], "queued")
        self.assertEqual(PhoneLeg.objects.get(call_id=waiting["id"]).route_state, "assigned")
        self.assertEqual(recover_human_timeouts(self.company.pk), 1)
        self.assertEqual(self.route(self.a, "third")["dispatch"], "queued")
