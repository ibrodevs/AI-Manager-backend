from datetime import datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.test import APIClient

from core import models as m
from core.auth import issue_session
from core.business_calendar import WEEK, SlotUnavailable
from core.business_crm import Conflict, all_transitions
from core.business_crm_models import CRMStatusConfig
from core.business_clinic_models import ClinicSpecialty, ClinicWait
from core.middleware import set_tenant
from .ops_business import OPERATIONS
from .types import Context


class GatewayBusinessOpsTests(TestCase):
    def setUp(self):
        self.z = ZoneInfo("Asia/Bishkek")
        self.day = timezone.localdate(timezone=self.z)+timedelta(days=4)
        self.company = m.Company.objects.create(name="Synthetic gateway clinic", sphere="polyclinic", timezone=str(self.z))
        self.actor, self.member = self.member_for(self.company, "admin")
        set_tenant(self.company.pk)
        window = {WEEK[self.day.weekday()]: [{"start": "09:00", "end": "15:00"}]}
        self.branch = m.Branch.objects.create(company=self.company, name="Lab Branch", hours=window)
        staff = m.Staff.objects.create(company=self.company, branch=self.branch, name="Lab Employee", hours=window)
        self.resource = m.Resource.objects.create(company=self.company, branch=self.branch, name="Lab Resource", staff=staff)
        self.service = m.Service.objects.create(company=self.company, name="Lab Service", duration_min=30, price_type="after_inspection", branch_ids=[str(self.branch.pk)])
        self.contact = m.Contact.objects.create(company=self.company, name="Lab Customer", phone="+12025550111")
        self.conversation = m.Conversation.objects.create(company=self.company, contact=self.contact, assignee=self.actor)
        self.ctx = Context(self.company, self.actor, self.member, self.conversation, uuid4(), timezone.now())
        self.addCleanup(set_tenant, self.company.pk)

    def member_for(self, company, role):
        u = get_user_model().objects.create_user(username=f"{role}-{company.pk}@example.invalid")
        set_tenant(company.pk)
        member = m.Membership.objects.create(company=company, user=u, role=role)
        return u, member

    def run_op(self, name, data=None, ctx=None):
        op = OPERATIONS[name]
        validated = op.input_serializer(data=data or {})
        self.assertTrue(validated.is_valid(), validated.errors)
        result = op.handler(ctx or self.ctx, validated.validated_data)
        # Check the serializer used by gateway dispatch can emit this result.
        return dict(op.output_serializer(result).data)

    def starts(self, h, min=0):
        return datetime.combine(self.day, time(h,min), self.z).isoformat()

    def booking_args(self, h, min=0):
        return {"resourceId": str(self.resource.pk), "serviceId": str(self.service.pk), "startsAt": self.starts(h,min)}

    def test_gateway_and_cabinet_share_real_calendar_and_appointment(self):
        self.assertEqual(self.run_op("find_customer")["contactId"], str(self.contact.pk))
        self.assertTrue(self.run_op("create_lead", {"title":"Synthetic visit","type":"booking"})["created"])
        self.assertFalse(self.run_op("create_lead", {"title":"Synthetic visit","type":"booking"})["created"])
        self.assertEqual(m.Lead.objects.filter(company=self.company).count(), 1)
        booking = self.run_op("create_booking", self.booking_args(10))
        self.assertEqual(booking["status"], "held")
        client = APIClient(HTTP_AUTHORIZATION=f"Bearer {issue_session(self.actor)}", HTTP_X_COMPANY_ID=str(self.company.pk))
        listed = client.get("/api/v1/business/calendar/bookings/", {"date": str(self.day)})
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertIn(booking["bookingId"], [x["id"] for x in listed.data["bookings"]])
        new_args = self.booking_args(10, 15)
        with self.assertRaises(SlotUnavailable):
            self.run_op("create_booking", new_args)
        self.assertEqual(m.Appointment.objects.filter(company=self.company).count(), 1)
        query = {k:v for k,v in self.booking_args(10).items() if k != "startsAt"}
        slots = self.run_op("get_available_slots", {**query, "date":str(self.day)})["slots"]
        self.assertNotIn(booking["startsAt"], [x["startsAt"] for x in slots])
        moved = self.run_op("reschedule_booking", {"bookingId":booking["bookingId"], "startsAt":self.starts(12)})
        self.assertNotEqual(moved["startsAt"], booking["startsAt"])
        result = self.run_op("cancel_booking", {"bookingId":booking["bookingId"]})
        self.assertEqual(result["status"], "cancelled")
        ordinary = client.get("/api/v1/business/calendar/bookings/", {"date": str(self.day)})
        self.assertEqual(ordinary.data["bookings"][0]["status"], "cancelled")
        unrelated = client.post("/api/v1/business/calendar/bookings/", {
            **self.booking_args(14), "contactId": str(self.contact.pk),
        }, format="json")
        self.assertEqual(unrelated.status_code, 201, unrelated.data)
        with self.assertRaises(NotFound):
            self.run_op("cancel_booking", {"bookingId":unrelated.data["id"]})
        self.assertEqual(m.Appointment.objects.get(pk=unrelated.data["id"]).status, "held")

    def test_only_conversation_contact_and_linked_lead_with_existing_transition_rules(self):
        other = m.Company.objects.create(name="Synthetic neighbor")
        _, neighbor_member = self.member_for(other, "admin")
        foreign = m.Contact.objects.create(company=other, name="Neighbor", phone="+12025550112")
        set_tenant(self.company.pk)
        with self.assertRaises(NotFound):
            self.run_op("find_customer", {"contactId":str(foreign.pk)})
        sibling = m.Contact.objects.create(company=self.company, name="Sibling", phone="+12025550113")
        with self.assertRaises(NotFound):
            self.run_op("find_customer", {"contactId":str(sibling.pk)})
        with self.assertRaises(NotFound):
            self.run_op("find_customer", ctx=Context(self.company, self.actor, neighbor_member, self.conversation, uuid4(), timezone.now()))
        lead = self.run_op("create_lead", {"title":"Synthetic case"})
        via_gateway = self.run_op("update_lead", {"leadId":lead["leadId"], "status":"in_progress"})
        self.assertEqual(via_gateway["status"], "in_progress")
        self.assertTrue(m.LeadEvent.objects.filter(company=self.company, lead_id=lead["leadId"], action="status").exists())
        transitions=all_transitions()
        transitions["in_progress"].remove("closed")
        CRMStatusConfig.objects.create(company=self.company, labels={"version":1,"labels":{},"transitions":transitions})
        with self.assertRaises(Conflict):
            self.run_op("update_lead", {"leadId":lead["leadId"], "status":"closed"})
        self.assertEqual(m.Lead.objects.get(pk=lead["leadId"]).status, "in_progress")

    def test_customer_creation_binds_to_current_conversation(self):
        self.conversation.contact = None
        self.conversation.save(update_fields=["contact"])
        self.assertFalse(self.run_op("find_customer")["found"])
        created = self.run_op("create_customer", {"name":"Local fixture","phone":"+12025550115"})
        self.assertTrue(created["created"])
        self.assertEqual(self.run_op("find_customer")["contactId"], created["contactId"])
        self.assertFalse(self.run_op("create_customer", {"name":"Local fixture","phone":"+12025550115"})["created"])
        self.assertEqual(m.Contact.objects.filter(company=self.company, phone="+12025550115").count(), 1)

    def test_clinic_shared_consent_status_and_staff_boundary(self):
        spec = ClinicSpecialty.objects.create(company=self.company, name="Synthetic specialty")
        args = {"specialtyId":str(spec.pk), "startsAt":self.starts(11), "endsAt":self.starts(13),
                "contactPreference":"callback","consent":False}
        with self.assertRaises(ValidationError):
            self.run_op("add_to_waitlist", args)
        self.assertFalse(ClinicWait.objects.filter(company=self.company).exists())
        row = self.run_op("add_to_waitlist", {**args, "consent":True})
        self.assertEqual(row["state"], "waiting")
        self.assertEqual(self.run_op("get_waitlist_status", {"waitlistId":row["waitlistId"]}), row)
        staff, member = self.member_for(self.company, "staff")
        ctx = Context(self.company, staff, member, self.conversation, uuid4(), timezone.now())
        with self.assertRaises(PermissionDenied):
            self.run_op("get_waitlist_status", {"waitlistId":row["waitlistId"]}, ctx)

    def test_postgresql_restricted_role_scopes_crm_and_calendar(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL roles and FORCE RLS required")
        with connection.cursor() as db:
            db.execute("SELECT rolsuper OR rolcreaterole FROM pg_roles WHERE rolname=current_user")
            if not db.fetchone()[0]:
                self.skipTest("test database migration user cannot create a disposable role")
        # Rollback tears down the temporary role and grants; normal application
        # queries below run as a non-owning role, not as the test migration user.
        with transaction.atomic():
            with connection.cursor() as db:
                db.execute("CREATE ROLE s6_business_lab_role NOLOGIN NOSUPERUSER NOBYPASSRLS")
                db.execute("GRANT USAGE ON SCHEMA public TO s6_business_lab_role")
                db.execute("GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO s6_business_lab_role")
                db.execute("GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO s6_business_lab_role")
                db.execute("SET LOCAL ROLE s6_business_lab_role")
                db.execute("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname=current_user")
                self.assertEqual(db.fetchone(), (False, False))
            try:
                set_tenant(self.company.pk)
                self.assertEqual(self.run_op("find_customer")["contactId"], str(self.contact.pk))
                query={k:v for k,v in self.booking_args(10).items() if k!="startsAt"}
                self.assertTrue(self.run_op("get_available_slots", {**query,"date":str(self.day)})["slots"])
                self.run_op("create_lead", {"title":"Runtime fixture visit", "type":"booking"})
                self.assertEqual(self.run_op("create_booking", self.booking_args(10))["status"], "held")
                set_tenant(uuid4())
                with self.assertRaises(NotFound):
                    self.run_op("find_customer")
            finally:
                with connection.cursor() as db:
                    db.execute("RESET ROLE")
                set_tenant(self.company.pk)
            transaction.set_rollback(True)
