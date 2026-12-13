from datetime import datetime, timedelta, timezone as utc
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .business_clinic_models import ClinicEvent, ClinicTicket


class ClinicFlowTests(TestCase):
    path = "/api/v1/business/clinic/"
    hour = datetime(2030, 1, 2, 3, 0, tzinfo=utc.utc)

    def setUp(self):
        self.now = self.hour - timedelta(days=1)
        self.clock = patch("django.utils.timezone.now", side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        self.company = m.Company.objects.create(name="Synthetic clinic", sphere="polyclinic")
        self.other = m.Company.objects.create(name="Synthetic other clinic", sphere="polyclinic")
        self.actor, self.staff, self.neighbor = [self.user(name, tenant, role) for name, tenant, role in (
            ("registrar", self.company, "admin"), ("assistant", self.company, "staff"), ("independent", self.other, "admin")
        )]
        self.desk = self.as_client(self.actor, self.company)
        self.branch = m.Branch.objects.create(company=self.company, name="Synthetic main office")
        self.a, self.b, self.c, self.d = [m.Contact.objects.create(company=self.company, name=f"Synthetic participant {n}", phone=f"+99655500910{n}") for n in range(4)]
        self.spec = self.add("specialties", {"name": "Synthetic specialty"})
        self.room = self.add("rooms", {"name": "Synthetic office", "branchId": str(self.branch.pk)})
        self.district = self.add("districts", {"name": "Synthetic district", "branchId": str(self.branch.pk), "coverage": "Pilot area"})
        self.hours = {day: [{"start":"08:00","end":"18:00"}] for day in ("mon","tue","wed","thu","fri","sat","sun")}
        self.doctor = self.add("doctors", self.doctor_data("Synthetic doctor"))

    def user(self, name, company, role):
        user = get_user_model().objects.create_user(username=f"{name}@example.invalid")
        m.Membership.objects.create(company=company, user=user, role=role)
        return user

    def as_client(self, user, company):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {issue_session(user)}", HTTP_X_COMPANY_ID=str(company.pk))
        return client

    def request(self, tail, data=None, expected=200):
        response = self.desk.post(self.path + tail, data or {}, format="json") if data is not None else self.desk.get(self.path + tail)
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def add(self, kind, data):
        return self.request(f"directory/{kind}/", data, 201)["id"]

    def doctor_data(self, name):
        return {"name": name, "specialtyId": self.spec, "roomId": self.room, "districtId": self.district, "hours": self.hours}

    def issue(self, starts=None, expected=201, *, doctor=None, opens=None):
        return self.request("tickets/", {
            "doctorId": doctor or self.doctor, "startsAt": [(x).isoformat() for x in (starts or [self.hour])],
            "opensAt": (opens or self.now).isoformat(), "durationMinutes": 20,
        }, expected)

    def join(self, person, *, priority=0, consent=True, expected=201, **extra):
        return self.request("wait/", {
            "contactId": str(person.pk), "specialtyId": self.spec, "districtId": self.district,
            "startsAt": self.now.isoformat(), "endsAt": (self.hour + timedelta(days=2)).isoformat(),
            "consent": consent, "priority": priority, "contactPreference": "callback", **extra,
        }, expected)

    def snapshot(self):
        return self.request("overview/")

    def states(self):
        return {w["name"]: w for w in self.snapshot()["waiting"]}

    def reserve(self, ticket, contact, attachment=False, expected=200):
        return self.request(f"tickets/{ticket}/reserve/", {"contactId": str(contact.pk), "attachmentChecked": attachment}, expected)

    def test_release_priority_fifo_decline_and_expiry_confirm_next(self):
        item = self.issue()["tickets"][0]
        self.reserve(item["id"], self.a)
        self.request(f"tickets/{item['id']}/confirm/", {})
        first = self.join(self.b)
        self.now += timedelta(seconds=1)
        preferred = self.join(self.c, priority=1)
        self.now += timedelta(seconds=1)
        last = self.join(self.d)
        self.assertEqual(self.states()[self.c.name]["position"], 1)
        self.assertEqual(self.states()[self.b.name]["position"], 2)
        self.request(f"tickets/{item['id']}/release/", {})
        offer = self.states()[self.c.name]
        self.assertEqual(offer["state"], "offered")
        self.assertEqual(offer["expiresAt"], self.now + timedelta(minutes=15))
        evt = ClinicEvent.objects.filter(company=self.company, kind="waitlist.offer").get()
        self.assertEqual(evt.occurred_at, self.now)
        self.assertEqual(evt.delivery, "recorded_no_provider")
        self.assertEqual(self.request(f"wait/{preferred['id']}/decline/", {})["state"], "declined")
        self.assertEqual(self.states()[self.b.name]["state"], "offered")
        self.now += timedelta(minutes=16)
        self.assertEqual(self.states()[self.b.name]["state"], "expired")
        self.assertEqual(self.states()[self.d.name]["state"], "offered")
        self.request(f"wait/{first['id']}/accept/", {}, 400)
        self.assertEqual(self.request(f"wait/{last['id']}/accept/", {})["state"], "accepted")
        snapshot = self.snapshot()
        self.assertEqual(snapshot["tickets"][0]["state"], "confirmed")
        self.assertEqual(snapshot["tickets"][0]["patientName"], self.d.name)
        self.assertEqual(ClinicEvent.objects.filter(company=self.company, kind="waitlist.offer").count(), 3)
        self.assertFalse(m.Outbox.objects.filter(company=self.company, kind="waitlist_offer").exists())
        self.assertEqual(m.Appointment.objects.filter(company=self.company, status="booked").count(), 2)

    def test_rejoin_at_expiry_does_not_need_a_worker_or_an_overview_read(self):
        old = self.join(self.a, endsAt=(self.now + timedelta(minutes=2)).isoformat())
        self.join(self.a, expected=400)
        self.now += timedelta(minutes=2)
        current = self.join(self.a)
        self.assertNotEqual(current["id"], old["id"])
        self.assertEqual((current["state"], current["position"]), ("waiting", 1))
        self.join(self.a, expected=400)
        self.assertEqual(ClinicEvent.objects.filter(company=self.company, kind="waitlist.expired").count(), 1)
        self.assertEqual(ClinicEvent.objects.filter(company=self.company, kind="waitlist.join").count(), 2)

    def test_rejoining_after_offer_expiry_keeps_existing_candidate_first(self):
        self.issue()
        old = self.join(self.a)
        self.assertEqual(old["state"], "offered")
        self.now += timedelta(seconds=1)
        successor = self.join(self.b)
        self.now += timedelta(minutes=16)
        new = self.join(self.a)
        self.assertEqual(new["state"], "waiting")
        # Check the effects of the POST before an overview read could advance the queue.
        self.assertEqual(ClinicEvent.objects.filter(company=self.company, kind="waitlist.offer").count(), 2)
        rows = {item["id"]: item["state"] for item in self.snapshot()["waiting"]}
        self.assertEqual(rows, {old["id"]: "expired", successor["id"]: "offered", new["id"]: "waiting"})

    def test_managed_tickets_share_the_calendar_and_room_without_duplicates(self):
        item = self.issue()["tickets"][0]
        self.issue(expected=400)
        second_doctor = self.add("doctors", self.doctor_data("Synthetic alternate doctor"))
        self.issue(expected=400, doctor=second_doctor)
        self.assertEqual(ClinicTicket.objects.filter(company=self.company).count(), 1)
        self.assertEqual(m.Appointment.objects.filter(company=self.company, status="blocked").count(), 2)
        self.reserve(item["id"], self.a)
        self.reserve(item["id"], self.b, expected=400)
        self.assertEqual(self.snapshot()["tickets"][0]["patientName"], self.a.name)
        self.assertEqual(self.desk.post("/api/v1/tickets/", {}, format="json").status_code, 405)

    def test_consent_minimal_fields_time_compatibility_and_attachment(self):
        self.join(self.a, consent=False, expected=400)
        self.join(self.a, reason="Unnecessary personal field", expected=400)
        self.add("policies", {"branchId": str(self.branch.pk), "attachmentRequired": True})
        item = self.issue()["tickets"][0]
        self.reserve(item["id"], self.b, expected=400)
        self.reserve(item["id"], self.b, attachment=True)
        start = self.hour + timedelta(hours=3)
        row = self.join(self.a, startsAt=start.isoformat(), attachmentChecked=True)
        self.join(self.a, attachmentChecked=True, expected=400)
        self.request(f"tickets/{item['id']}/release/", {})
        self.assertEqual(self.states()[self.a.name]["state"], "waiting")
        self.assertEqual(self.request(f"wait/{row['id']}/remove/", {})["state"], "removed")

    def test_batch_scheduled_open_move_and_historical_data(self):
        opens = self.now + timedelta(minutes=5)
        batch = self.issue([self.hour, self.hour+timedelta(minutes=20)], opens=opens)["tickets"]
        self.assertEqual([item["state"] for item in batch], ["scheduled", "scheduled"])
        self.now = opens
        self.assertTrue(all(x["state"] == "open" for x in self.snapshot()["tickets"]))
        self.reserve(batch[0]["id"], self.a)
        self.request(f"tickets/{batch[0]['id']}/move/", {"ticketId": batch[1]["id"]})
        self.assertEqual({x["id"]: x["state"] for x in self.snapshot()["tickets"]}, {batch[0]["id"]:"open",batch[1]["id"]:"reserved"})
        m.Ticket.objects.create(company=self.company, doctor="Synthetic historical doctor", specialty="Synthetic historical specialty",
                                starts_at=self.hour, opens_at=self.now, contact_name="Synthetic personal", contact_phone="+996555099999")
        snapshot = self.snapshot()
        self.assertEqual(snapshot["legacyTickets"], 1)
        self.assertNotIn("contact_name", snapshot["legacyTicketRows"][0])
        self.assertNotIn("+996555099999", str(snapshot["legacyTicketRows"]))

    def test_receipt_and_department_are_tenant_and_role_scoped(self):
        item = self.issue()["tickets"][0]
        viewer = self.as_client(self.staff, self.company)
        self.assertEqual(viewer.get(self.path + "overview/").status_code, 403)
        self.assertEqual(viewer.get(self.path + "patients/", {"search": "participant"}).status_code, 403)
        self.assertEqual(viewer.get("/api/v1/read/getCalendar/").data["tickets"], [])
        neighbor = self.as_client(self.neighbor, self.other)
        self.assertEqual(neighbor.get(self.path+"overview/").data["tickets"], [])
        self.assertEqual(neighbor.post(self.path+f"tickets/{item['id']}/confirm/", {}, format="json").status_code, 404)
        self.assertEqual(neighbor.get(self.path+"patients/", {"search":"participant"}).data["results"], [])
        self.assertEqual(self.snapshot()["tickets"][0]["state"], "open")
