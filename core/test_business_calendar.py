from datetime import datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .business_calendar import WEEK


BASE = "/api/v1/business/calendar/"


class BusinessCalendarTests(TestCase):
    def setUp(self):
        self.company = m.Company.objects.create(name="Synthetic studio", timezone="Asia/Bishkek")
        self.other = m.Company.objects.create(name="Other studio", timezone="UTC")
        self.z = ZoneInfo("Asia/Bishkek")
        self.date = timezone.localdate(timezone=self.z) + timedelta(days=4)
        self.active_day = WEEK[self.date.weekday()]
        self.branch = m.Branch.objects.create(
            company=self.company, name="Synthetic branch", hours={self.active_day: [
                {"start": "08:00", "end": "12:00"}, {"start": "13:00", "end": "17:00"},
            ]})
        self.staff = m.Staff.objects.create(
            company=self.company, name="Synthetic specialist", branch=self.branch, hours={self.active_day: [
                {"start": "09:00", "end": "13:00"}, {"start": "14:00", "end": "18:00"},
            ]})
        self.resource = m.Resource.objects.create(company=self.company, name="Chair 1", branch=self.branch, staff=self.staff)
        self.second = m.Resource.objects.create(company=self.company, name="Chair 2", branch=self.branch, staff=self.staff)
        self.service = m.Service.objects.create(company=self.company, name="Synthetic consult", duration_min=45,
                                                price_type="after_inspection", branch_ids=[str(self.branch.pk)])
        self.contact = m.Contact.objects.create(company=self.company, name="Synthetic client", phone="+996555000090")
        self.owner, self.client = self.login(self.company)
        _, self.outside = self.login(self.other)

    @staticmethod
    def login(company, role="owner", branches=()):
        User = get_user_model()
        login = f"calendar-{role}-{company.pk}@example.test"
        user = User.objects.create_user(username=login, email=login)
        m.Membership.objects.create(company=company, user=user, role=role, branch_ids=[str(x) for x in branches])
        client = APIClient(HTTP_AUTHORIZATION="Bearer " + issue_session(user, role == "owner"),
                           HTTP_X_COMPANY_ID=str(company.pk))
        return user, client

    def start(self, hour, minute=0, day=None):
        return datetime.combine(day or self.date, time(hour, minute), self.z)

    def query(self, client=None, resource=None, day=None):
        return (client or self.client).get(BASE + "slots/", {
            "date": day or self.date, "resourceId": (resource or self.resource).pk, "serviceId": self.service.pk,
        })

    def make(self, start=None, **kwargs):
        data = {"resourceId": str(self.resource.pk), "contactId": str(self.contact.pk),
                "serviceId": str(self.service.pk), "startsAt": (start or self.start(10)).isoformat()}
        return self.client.post(BASE + "bookings/", {**data, **kwargs}, format="json")

    def times(self, response):
        self.assertEqual(response.status_code, 200, response.data)
        return {datetime.fromisoformat(x["startsAt"]).astimezone(self.z).strftime("%H:%M"): x
                for x in response.data["slots"]}

    def test_branch_staff_intersection_duration_and_rules(self):
        slots = self.times(self.query())
        self.assertIn("09:00", slots)
        self.assertNotIn("08:30", slots)
        self.assertNotIn("11:30", slots)
        self.assertNotIn("13:00", slots)
        self.assertIn("14:00", slots)
        data = slots["14:00"]
        self.assertEqual(datetime.fromisoformat(data["endsAt"]) - datetime.fromisoformat(data["startsAt"]), timedelta(minutes=45))
        weekend = self.times(self.query(day=self.date+timedelta(days=1)))
        self.assertEqual(weekend, {})
        response = self.client.put(BASE+"rules/", {"bufferBeforeMin": 15, "bufferAfterMin": 15, "changeNoticeMin": 60}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        slots = self.times(self.query())
        self.assertNotIn("09:00", slots)
        self.assertIn("09:15", slots)

    def test_exception_closes_branch_and_is_only_owner_writable(self):
        payload = {"date": str(self.date), "branchId": str(self.branch.pk), "windows": [], "label": "Synthetic vacation"}
        _, admin = self.login(self.company, "admin")
        self.assertEqual(admin.put(BASE+"exceptions/", payload, format="json").status_code, 403)
        row = self.client.put(BASE+"exceptions/", payload, format="json")
        self.assertEqual(row.status_code, 200, row.data)
        self.assertEqual(self.times(self.query()), {})
        self.assertEqual(self.make().status_code, 400)
        self.assertEqual(self.client.delete(BASE+f"exceptions/{row.data['id']}/").status_code, 204)
        self.assertIn("10:00", self.times(self.query()))

    def test_create_confirm_move_cancel_audit_and_real_duration(self):
        start = self.start(10)
        first = self.make(start.astimezone(ZoneInfo("UTC")))
        self.assertEqual(first.status_code, 201, first.data)
        uid = first.data["id"]
        uri = BASE + f"bookings/{uid}/"
        listed = self.client.get(BASE + "bookings/", {"date": self.date, "branchId": self.branch.pk})
        self.assertEqual([x["status"] for x in listed.data["bookings"]], ["held"])
        again = self.make()
        self.assertEqual((again.status_code, again.data["code"]), (409, "slot_unavailable"))
        self.assertFalse(self.times(self.query())["10:00"]["available"])
        self.assertEqual(self.client.post(uri+"status/", {"status": "booked"}, format="json").status_code, 200)
        move = self.client.patch(uri, {"startsAt": self.start(14).isoformat(), "note": "Synthetic move"}, format="json")
        self.assertEqual(move.status_code, 200, move.data)
        self.assertEqual(move.data["status"], "booked")
        self.assertEqual(self.client.post(uri+"status/", {"status":"cancelled"}, format="json").status_code, 200)
        persisted = m.Appointment.objects.get(pk=uid)
        self.assertEqual((persisted.starts_at,persisted.ends_at,persisted.status),
                        (self.start(14), self.start(14,45), "cancelled"))
        self.assertEqual([x["action"] for x in self.client.get(uri+"history/").data["history"]],
                         ["calendar.cancelled","calendar.moved","calendar.booked","calendar.created"])
        self.assertEqual(m.Notification.objects.filter(company=self.company, kind="calendar").count(),4)
        self.assertTrue(self.times(self.query())["14:00"]["available"])
        self.assertEqual(self.outside.get(uri).status_code,404)
        self.assertEqual(self.outside.get(uri+"history/").status_code,404)

    def test_specialist_cannot_be_booked_twice_across_resources(self):
        self.assertEqual(self.make().status_code,201)
        self.assertFalse(self.times(self.query(resource=self.second))["10:00"]["available"])
        contested=self.make(resourceId=str(self.second.pk))
        self.assertEqual((contested.status_code,contested.data["code"]),(409,"slot_unavailable"))
        self.assertEqual(m.Appointment.objects.count(),1)

    def test_only_assigned_staff_can_update_bookings(self):
        worker, client=self.login(self.company,"staff",[self.branch.pk])
        direct=self.make()
        self.assertEqual(direct.status_code,201,direct.data)
        uri=BASE+f"bookings/{direct.data['id']}/"
        self.assertEqual(client.get(uri).status_code,404)
        self.assertEqual(client.post(uri+"status/",{"status":"booked"},format="json").status_code,404)
        lead=m.Lead.objects.create(company=self.company,number=91,title="Synthetic lead", contact=self.contact, assignee=worker)
        allowed=self.make(self.start(14),leadId=str(lead.pk))
        self.assertEqual(allowed.status_code,201,allowed.data)
        own=BASE+f"bookings/{allowed.data['id']}/status/"
        self.assertEqual(client.post(own,{"status":"booked"},format="json").status_code,200)
        _, accountant=self.login(self.company,"accountant")
        self.assertEqual(accountant.get(BASE+"options/").status_code,403)

    def test_legacy_command_does_not_bypass_existing_schedule(self):
        bad = self.client.post("/api/v1/commands/createAppointment/",{"args":[{
            "resourceId":str(self.resource.pk),"serviceId":str(self.service.pk),"durationMin":15,
            "contactName":"Synthetic visitor","contactPhone":"+996555000091","startsAt":self.start(13).isoformat(),
        }]},format="json")
        self.assertEqual(bad.status_code,400,bad.data)
        self.assertFalse(m.Appointment.objects.exists())


    def test_service_must_be_offered_at_branch_and_resource_cannot_be_clinic(self):
        other_branch=m.Branch.objects.create(company=self.company,name="Synthetic annex",hours=self.branch.hours)
        annex=m.Resource.objects.create(company=self.company,name="Annex",branch=other_branch)
        self.assertEqual(self.query(resource=annex).status_code,400)
        self.assertEqual(self.make(resourceId=str(annex.pk)).status_code,400)
        clinic=m.Resource.objects.create(company=self.company,name="Clinic room",branch=self.branch,kind="clinic_room")
        self.assertEqual(self.make(resourceId=str(clinic.pk)).status_code,400)
        self.assertEqual(self.client.patch(f"/api/v1/resources/{clinic.pk}/",{"name":"Other room"},format="json").status_code,403)
        self.assertEqual(self.client.delete(f"/api/v1/resources/{clinic.pk}/").status_code,403)

    def test_dst_slots_use_real_instants_and_skip_spring_gap(self):
        zone=ZoneInfo("America/New_York")
        self.company.timezone=str(zone)
        self.company.save(update_fields=["timezone"])
        self.staff.hours={name:[{"start":"00:00","end":"04:00"}] for name in WEEK}
        self.branch.hours=self.staff.hours
        self.staff.save(update_fields=["hours"])
        self.branch.save(update_fields=["hours"])
        self.service.duration_min=15
        self.service.save(update_fields=["duration_min"])
        today=timezone.localdate(timezone=zone)
        days=[today+timedelta(days=i) for i in range(1,366)]
        durations={d: datetime.combine(d+timedelta(days=1),time(),zone).astimezone(dt_timezone.utc)
                    - datetime.combine(d,time(),zone).astimezone(dt_timezone.utc) for d in days}
        spring=next(d for d,h in durations.items() if h==timedelta(hours=23))
        fall=next(d for d,h in durations.items() if h==timedelta(hours=25))
        spring_response=self.query(day=spring)
        self.assertEqual(spring_response.status_code,200,spring_response.data)
        self.assertTrue(spring_response.data['slots'])
        self.assertNotIn(2,{datetime.fromisoformat(x['startsAt']).astimezone(zone).hour for x in spring_response.data['slots']})
        fall_response=self.query(day=fall)
        self.assertEqual(fall_response.status_code,200,fall_response.data)
        repeated=[datetime.fromisoformat(x['startsAt']) for x in fall_response.data['slots']
                  if datetime.fromisoformat(x['startsAt']).astimezone(zone).strftime("%H:%M")=="01:00"]
        self.assertEqual(len(repeated),2)
        self.assertEqual(repeated[1]-repeated[0],timedelta(hours=1))
        self.assertTrue(all(datetime.fromisoformat(x["endsAt"])-datetime.fromisoformat(x["startsAt"])==timedelta(minutes=15)
                            for x in [*spring_response.data["slots"],*fall_response.data["slots"]]))

    def test_past_booking_and_change_cutoff_are_denied(self):
        previous = timezone.localdate(timezone=self.z) - timedelta(days=1)
        self.assertEqual(self.make(self.start(10, day=previous)).status_code, 400)
        booking = self.make()
        self.assertEqual(booking.status_code, 201, booking.data)
        uid = booking.data["id"]
        uri = BASE + f"bookings/{uid}/"
        from unittest.mock import patch
        m.AccessSession.objects.filter(user=self.owner).update(expires_at=self.start(10)+timedelta(days=1))
        with patch("core.business_calendar.timezone.now", return_value=self.start(9, 30)):
            controls = self.client.put(BASE+"rules/", {"bufferBeforeMin":0,"bufferAfterMin":0,"changeNoticeMin":60}, format="json")
            self.assertEqual(controls.status_code, 200, controls.data)
            late_cancel = self.client.post(uri+"status/", {"status":"cancelled"}, format="json")
            self.assertEqual(late_cancel.status_code,400,late_cancel.data)
            late_move = self.client.patch(uri, {"startsAt":self.start(14).isoformat()}, format="json")
            self.assertEqual(late_move.status_code, 400, late_move.data)
        self.assertEqual(m.Appointment.objects.get(pk=uid).status,"held")

    def test_historical_pair_schedule_is_not_treated_as_closed(self):
        self.branch.hours = {self.active_day: [["09:00", "11:00"]]}
        self.branch.save(update_fields=["hours"])
        self.assertIn("10:00", self.times(self.query()))
        self.assertNotIn("11:00", self.times(self.query()))
        entry = self.make()
        self.assertEqual(entry.status_code, 201, entry.data)
