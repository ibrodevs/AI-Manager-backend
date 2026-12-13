"""Synthetic menu → real anonymous demo services. No provider or media network."""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, ValidationError

from core import models as m
from core.demonstration.models import DemoQuota
from core.middleware import set_tenant

from .demo_ivr import MENU_EVENT, ROLE_BY_KEY, SyntheticDemoMenu
from .models_phone import PhonePolicy
from .phone import ReusedPhoneEvent, receive_event, receive_route


@override_settings(DEBUG=True, DEMONSTRATION_ENABLED=True, DEMONSTRATION_SYNTHETIC_ONLY=True,
                   DEMONSTRATION_TTL_MINUTES=15, DEMONSTRATION_HOURLY_LIMIT=60)
class DemoMenuTests(TestCase):
    def setUp(self):
        self.company = m.Company.objects.create(name="Synthetic menu")
        set_tenant(self.company.pk)
        self.number = m.PhoneNumber.objects.create(company=self.company, e164="+12025550149", lines=1)
        self.policy = PhonePolicy.objects.create(company=self.company, number=self.number, mode="ivr",
                                                 asset_ref="synthetic-menu", pool="demo", max_queue=1)
        guard = patch.dict("os.environ", {"STAGE4_PHONE_SYNTHETIC": "1",
                                          "STAGE4_PHONE_DEMO_TENANT": str(self.company.pk)})
        guard.start()
        self.addCleanup(guard.stop)
        self.call = self.route("active-demo")
        self.menu = SyntheticDemoMenu(self.company.pk, self.call["id"])

    def route(self, key, direction="inbound"):
        return receive_route({"numberId": self.number.pk, "pool": "demo", "direction": direction,
                              "caller": "+12025550150", "externalId": key},
                             source="synthetic", tenant=self.company)

    def event(self, kind, seq=1):
        return receive_event({"numberId": self.number.pk, "pool": "demo", "externalId": "active-demo",
                              "eventId": "state-" + str(seq), "event": kind, "sequence": seq},
                             source="synthetic", tenant=self.company)

    def test_six_roles_then_one_lead_and_booking_no_delivery_or_tenant_crm(self):
        self.assertEqual(self.call["dispatch"], "assigned")
        self.assertFalse(self.call["outboundConnection"])
        self.event("answered")
        for key, role in ROLE_BY_KEY.items():
            reply = self.menu.press(key, request_id=uuid4(), sequence=int(key))
            self.assertEqual(reply["role"], role)
            self.assertFalse(reply["network"])
        lead_key = uuid4()
        self.assertTrue(self.menu.press("7", request_id=lead_key, sequence=7)["hasDemoLead"])
        self.assertTrue(self.menu.press("7", request_id=lead_key, sequence=7)["duplicate"])
        with self.assertRaises(ReusedPhoneEvent):
            self.menu.press("8", request_id=lead_key, sequence=7)
        booking_key = uuid4()
        reply = self.menu.press("8", request_id=booking_key, sequence=8)
        self.assertTrue(reply["hasDemoBooking"])
        self.assertTrue(self.menu.press("8", request_id=booking_key, sequence=8)["duplicate"])
        with self.assertRaises(APIException) as conflict:
            self.menu.press("8", request_id=uuid4(), sequence=9)
        self.assertEqual(conflict.exception.status_code, 409)
        end = uuid4()
        summary = self.menu.press("#", request_id=end, sequence=9)
        self.assertEqual(summary, {"state": "finished", "role": "general", "network": False,
                                   "hasDemoBooking": True, "hasDemoLead": True, "duplicate": False})
        self.assertTrue(self.menu.press("#", request_id=end, sequence=9)["duplicate"])
        self.assertEqual(DemoQuota.objects.get().created, 1)
        self.assertEqual(m.CallEvent.objects.filter(kind=MENU_EVENT, payload={}).count(), 9)
        self.assertEqual(self.event("completed", 2)["state"], "ended")
        self.assertFalse(m.Lead.objects.filter(company=self.company).exists())
        self.assertFalse(m.Appointment.objects.filter(company=self.company).exists())
        self.assertFalse(m.Contact.objects.filter(company=self.company).exists())

    def test_assignment_current_policy_and_one_menu_per_live_leg(self):
        with self.assertRaises(NotFound):
            self.menu.press("1", request_id=uuid4(), sequence=1)
        self.event("answered")
        second = self.route("queued-demo")
        self.assertEqual(second["dispatch"], "queued")
        with self.assertRaises(NotFound):
            SyntheticDemoMenu(self.company.pk, second["id"]).press("1", request_id=uuid4(), sequence=1)
        with self.assertRaises(ValidationError):
            self.menu.press("8", request_id=uuid4(), sequence=1)
        self.menu.press("3", request_id=uuid4(), sequence=1)
        with self.assertRaises(ReusedPhoneEvent):
            SyntheticDemoMenu(self.company.pk, self.call["id"]).press("1", request_id=uuid4(), sequence=2)
        self.assertEqual(DemoQuota.objects.get().created, 1)
        self.policy.mode = "callback"
        self.policy.save(update_fields=["mode"])
        with self.assertRaises(NotFound):
            self.menu.press("7", request_id=uuid4(), sequence=2)

    def test_does_not_collect_outbound_target_or_start_when_disabled(self):
        self.assertEqual(m.Call.objects.get(pk=self.call["id"]).caller, "")
        self.assertEqual(self.route("waiting")["dispatch"], "queued")
        overflow = self.route("overflow")
        self.assertEqual(overflow["dispatch"], "callback")
        self.assertFalse(m.Call.objects.get(pk=overflow["id"]).caller)
        self.assertFalse(m.Lead.objects.filter(company=self.company).exists())
        with self.assertRaises(ValidationError):
            self.route("outbound-demo", direction="outbound")
        self.event("answered")
        with override_settings(DEBUG=False), self.assertRaises(NotFound):
            self.menu.press("4", request_id=uuid4(), sequence=1)
        with patch.dict("os.environ", {"STAGE4_PHONE_DEMO_TENANT": ""}), self.assertRaises(NotFound):
            self.menu.press("4", request_id=uuid4(), sequence=1)
        with override_settings(DEMONSTRATION_SYNTHETIC_ONLY=False), self.assertRaises(NotFound):
            self.menu.press("4", request_id=uuid4(), sequence=1)
        self.assertFalse(DemoQuota.objects.exists())

    def test_expired_call_and_late_or_non_menu_digits_are_not_mistaken_for_actions(self):
        self.event("answered")
        with self.assertRaises(ValidationError):
            self.menu.press("12", request_id=uuid4(), sequence=1)
        with self.assertRaises(ReusedPhoneEvent):
            self.menu.press("1", request_id=uuid4(), sequence=2)
        self.menu.press("6", request_id=uuid4(), sequence=1)
        m.Call.objects.filter(pk=self.call["id"]).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(NotFound):
            self.menu.press("7", request_id=uuid4(), sequence=2)
        self.assertEqual(m.CallEvent.objects.filter(kind=MENU_EVENT).count(), 1)
