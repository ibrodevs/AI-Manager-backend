from datetime import datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from . import models as m
from .auth import issue_session
from .business_calendar import WEEK
from .communications.delivery_worker import tick
from .gateway6.event_models import GatewayEvent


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
        self.assertEqual(tick(restrict_company=self.company.pk)["failed"], 0)
        notices = m.Notification.objects.filter(company=self.company, user=self.owner)
        self.assertCountEqual(notices.values_list("kind", flat=True),
                              ["appointment.created", "calendar", "appointment.moved", "appointment.cancelled"])
        self.assertEqual(notices.get(kind="calendar").title, "Запись подтверждена")
        self.assertTrue(self.times(self.query())["14:00"]["available"])
        self.assertEqual(self.outside.get(uri).status_code,404)
        self.assertEqual(self.outside.get(uri+"history/").status_code,404)

    def test_profile_opt_out_covers_crm_calendar_and_queue_without_muting_another_operator(self):
        second, _ = self.login(self.company, "admin")
        def toggle(enabled):
            profile = self.client.patch("/api/v1/auth/profile/", {"notifications": enabled}, format="json")
            self.assertEqual(profile.status_code, 200, profile.data)
            self.assertIs(profile.data["notifications"], enabled)

        def create_lead():
            response = self.client.post("/api/v1/leads/", {"title": "Synthetic business enquiry", "type": "other"}, format="json")
            self.assertEqual(response.status_code, 201, response.data)

        toggle(False)
        create_lead()
        first = self.make()
        self.assertEqual(first.status_code, 201, first.data)
        confirm = self.client.post(BASE + f"bookings/{first.data['id']}/status/", {"status": "booked"}, format="json")
        self.assertEqual(confirm.status_code, 200, confirm.data)
        notes = m.Notification.objects.filter(company=self.company)
        self.assertFalse(notes.filter(user=self.owner).exists())
        self.assertEqual(tick(restrict_company=self.company.pk)["failed"], 0)
        self.assertFalse(notes.filter(user=self.owner).exists())
        self.assertCountEqual(notes.filter(user=second).values_list("kind", flat=True), ["lead.new", "appointment.created"])

        toggle(True)
        create_lead()
        self.assertEqual(self.make(self.start(14)).status_code, 201)
        self.assertEqual(tick(restrict_company=self.company.pk)["failed"], 0)
        self.assertCountEqual(notes.filter(user=self.owner).values_list("kind", flat=True),
                              ["lead.new", "staff.assigned", "appointment.created"])

    def test_note_edits_are_not_moves_and_repeats_do_not_invent_releases(self):
        uid = self.make().data["id"]
        url = BASE + f"bookings/{uid}/"
        for _ in range(2):
            edit = self.client.post("/api/v1/commands/updateAppointment/",
                                    {"args": [uid, {"note": "Private draft"}]}, format="json")
            self.assertEqual(edit.status_code, 200, edit.data)
        for _ in range(2):
            edit = self.client.patch(url, {"note": "Private update"}, format="json")
            self.assertEqual(edit.status_code, 200, edit.data)
        history = self.client.get(url + "history/").data["history"]
        self.assertEqual([item["action"] for item in history], ["calendar.updated", "calendar.updated", "calendar.created"])
        self.assertEqual(history[0]["after"]["fields"], ["note"])
        self.assertNotIn("Private", str(history))
        events = GatewayEvent.objects.filter(company=self.company, object_id=uid)
        self.assertEqual(list(events.values_list("kind", flat=True)), ["booking.created"])
        for _ in range(2):
            move = self.client.post("/api/v1/commands/moveAppointment/",
                                    {"args": [uid, {"startsAt": self.start(14).isoformat()}]}, format="json")
            self.assertEqual(move.status_code, 200, move.data)
        self.assertEqual(events.filter(kind="booking.rescheduled").count(), 1)
        self.assertEqual(events.filter(kind="slot.released").count(), 1)
        audit = m.Audit.objects.get(company=self.company, entity=uid, action="calendar.moved")
        self.assertNotEqual(audit.before["startsAt"], audit.after["startsAt"])
        self.assertEqual(audit.actor_name, f"user:{self.owner.pk}")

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

    @staticmethod
    def expected(booking):
        return {k: booking[k] for k in ("status", "startsAt", "endsAt", "resourceId",
                                        "serviceId", "contactId", "leadId")}

    def test_status_is_for_the_slot_the_operator_reviewed(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        for target in (self.branch, self.staff):
            target.hours = {self.active_day: [{"start": "08:00", "end": "18:00"}]}
            target.save(update_fields=["hours"])
        _, second = self.login(self.company, "admin")
        first = self.make(self.start(8))
        self.assertEqual(first.status_code, 201)
        url = BASE + f"bookings/{first.data['id']}/"
        shown = self.client.get(BASE + "bookings/", {"date": self.date}).json()["bookings"][0]
        self.assertEqual(self.expected(first.json()), self.expected(shown))
        self.assertEqual(self.expected(second.get(url).json()), self.expected(shown))
        moved = second.patch(url, {"startsAt": self.start(17, 15).isoformat()}, format="json")
        self.assertEqual(moved.status_code, 200)
        self.assertEqual(moved.data["status"], "held")
        request = {"status": "booked", "expected": self.expected(shown)}
        with CaptureQueriesContext(connection) as queries:
            stale = self.client.post(url + "status/", request, format="json")
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertEqual(stale.json(), {"code": "booking_changed",
            "detail": "Запись изменилась. Обновите календарь и проверьте её ещё раз."})
        statements = [q["sql"].lstrip() for q in queries]
        self.assertFalse(any(sql.startswith(("UPDATE ", "INSERT ", "DELETE ")) for sql in statements))
        if connection.vendor == "postgresql":
            locks = [sql for sql in statements if "FOR UPDATE" in sql]
            self.assertIn('FROM "core_company"', locks[0])
            self.assertIn('FROM "core_appointment"', locks[1])
        fresh = self.client.get(url).json()
        self.assertEqual(self.expected(fresh), self.expected(moved.json()))
        self.assertEqual(datetime.fromisoformat(fresh["startsAt"]), self.start(17, 15))
        self.assertEqual([row["action"] for row in self.client.get(url + "history/").data["history"]],
                         ["calendar.moved", "calendar.created"])
        # Same instant with explicit offset and trailing fractional zeros is still the reviewed slot.
        reviewed = self.expected(fresh)
        reviewed["startsAt"] = self.start(17, 15).isoformat(timespec="milliseconds")
        result = self.client.post(url + "status/", {"status": "booked", "expected": reviewed}, format="json")
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data["status"], "booked")
        # A second operator still sees the old held state at the same time.
        again = second.post(url + "status/", {"status": "cancelled", "expected": self.expected(moved.json())},
                            format="json")
        self.assertEqual((again.status_code, again.data["code"]), (409, "booking_changed"))
        self.assertEqual(m.Appointment.objects.get(pk=fresh["id"]).status, "booked")
        self.assertEqual(m.Audit.objects.filter(company=self.company, action="calendar.booked").count(), 1)
        self.assertEqual(m.Notification.objects.filter(company=self.company, kind="calendar").count(), 1)

    def test_status_observes_links_even_when_the_time_does_not_change(self):
        _, second = self.login(self.company, "admin")
        booking = self.make().json()
        url = BASE + f"bookings/{booking['id']}/"
        contact = m.Contact.objects.create(company=self.company, name="Synthetic correction")
        lead = m.Lead.objects.create(company=self.company, number=97, contact=contact, title="Synthetic", type="other")
        service = m.Service.objects.create(company=self.company, name="Other service", duration_min=45,
                                           price_type="after_inspection", branch_ids=[str(self.branch.pk)])
        for field, value in (("resourceId", self.second.pk), ("serviceId", service.pk),
                             ("contactId", contact.pk), ("leadId", lead.pk)):
            with self.subTest(field=field):
                observed = self.expected(booking)
                move = second.patch(url, {field: str(value)}, format="json")
                self.assertEqual(move.status_code, 200, move.data)
                booking = move.json()
                self.assertEqual(self.expected(booking), {**observed, field: str(value)})
                stale = self.client.post(url + "status/", {"status": "booked", "expected": observed}, format="json")
                self.assertEqual((stale.status_code, stale.data["code"]), (409, "booking_changed"))
        self.assertEqual(self.client.get(url).data["status"], "held")
        ok = self.client.post(url + "status/", {"status": "booked", "expected": self.expected(booking)}, format="json")
        self.assertEqual(ok.status_code, 200)

    def test_incomplete_expected_never_becomes_an_unconditional_update(self):
        booking = self.make().json()
        url = BASE + f"bookings/{booking['id']}/status/"
        expected = self.expected(booking)
        invalid = [None, {}, {**expected, "startsAt": "2026-12-13T12:00:00"}, {**expected, "resourceId": None}]
        invalid.extend({k: v for k, v in expected.items() if k != key} for key in expected)
        for value in invalid:
            result = self.client.post(url, {"status": "booked", "expected": value}, format="json")
            self.assertEqual(result.status_code, 400, result.data)
            self.assertIn("expected", result.data["fields"])
        form = self.client.post(url, {"status": "booked", "expected": ""}, format="multipart")
        self.assertEqual(form.status_code, 400, form.data)
        self.assertEqual(m.Appointment.objects.get(pk=booking["id"]).status, "held")
        self.assertEqual(self.client.post(url, {"status": "booked"}, format="json").status_code, 200)

    def test_calendar_command_reviews_the_same_slot_as_the_typed_endpoint(self):
        _, second = self.login(self.company, "admin")
        pk = self.make().json()["id"]
        url = BASE + f"bookings/{pk}/"
        command = "/api/v1/commands/setAppointmentStatus/"

        def observed():
            slots = self.client.get("/api/v1/read/getCalendar/").json()["appointments"]
            return self.expected(next(row for row in slots if row["id"] == pk))

        def decide(state, expected):
            return self.client.post(command, {"args": [pk, {"status": state, "expected": expected}]}, format="json")

        shown = observed()
        moved = second.patch(url, {"startsAt": self.start(14).isoformat()}, format="json")
        self.assertEqual(moved.status_code, 200, moved.data)
        for state in ("booked", "cancelled"):
            stale = decide(state, shown)
            self.assertEqual((stale.status_code, stale.json()["code"]), (409, "booking_changed"))
        fresh = observed()
        self.assertEqual(fresh, self.expected(moved.json()))
        self.assertEqual(fresh["status"], "held")
        self.assertEqual(m.Audit.objects.filter(company=self.company, entity=pk).count(), 2)
        self.assertFalse(m.Notification.objects.filter(company=self.company, kind="calendar").exists())
        booked = decide("booked", fresh)
        self.assertEqual(booked.status_code, 200, booked.data)
        self.assertEqual(booked.json(), self.client.get(url).json())
        self.assertEqual(booked.json()["status"], "booked")

        # A board action after another move cannot decide on the new booking.
        on_board = observed()
        move = second.post("/api/v1/commands/moveAppointment/",
                           {"args": [pk, {"startsAt": self.start(15).isoformat()}]}, format="json")
        self.assertEqual(move.status_code, 200, move.data)
        self.assertEqual(move.json()["status"], "booked")
        for state in ("done", "no_show", "cancelled"):
            stale = decide(state, on_board)
            self.assertEqual((stale.status_code, stale.json()["code"]), (409, "booking_changed"))
        current = observed()
        self.assertEqual(current, self.expected(move.json()))
        self.assertEqual(decide("done", current).status_code, 400)  # The new time is still in the future.
        self.assertEqual(decide("cancelled", current).status_code, 200)
        history = self.client.get(url + "history/").json()["history"]
        self.assertEqual([row["action"] for row in history], ["calendar.cancelled", "calendar.moved",
                         "calendar.booked", "calendar.moved", "calendar.created"])

    def test_calendar_command_requires_the_snapshot_only_for_the_reviewed_form(self):
        worker, staff = self.login(self.company, "staff", [self.branch.pk])
        lead = m.Lead.objects.create(company=self.company, number=103, title="Synthetic visit",
                                     contact=self.contact, assignee=worker)
        booking = self.make(leadId=str(lead.pk)).json()
        pk, expected = booking["id"], self.expected(booking)
        command = "/api/v1/commands/setAppointmentStatus/"
        valid = {"status": "booked", "expected": expected}
        for args in ([pk, {"status": "booked"}], [pk, {**valid, "expected": None}],
                     [pk, {**valid, "expected": {}}], [pk, {"expected": expected}],
                     [pk, {**valid, "expected": {k: v for k, v in expected.items() if k != "leadId"}}],
                     [pk, {**valid, "note": "not a status field"}], [pk, "booked", expected]):
            result = self.client.post(command, {"args": args}, format="json")
            self.assertEqual((result.status_code, result.json()["code"]), (400, "invalid"))
        self.assertEqual(staff.post(command, {"args": [pk, valid]}, format="json").status_code, 403)
        self.assertEqual(m.Appointment.objects.get(pk=pk).status, "held")
        self.assertFalse(m.Audit.objects.filter(company=self.company, action="calendar.booked").exists())
        legacy = self.client.post(command, {"args": [pk, "booked"]}, format="json")
        self.assertEqual(legacy.status_code, 200, legacy.data)
        self.assertEqual(legacy.json()["status"], "booked")
