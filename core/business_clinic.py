"""Clinic registry, ticket inventory, consent-based waitlist; no external delivery."""
import hashlib
import re
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from drf_spectacular.utils import extend_schema, OpenApiTypes
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from . import models as m, services as s
from .api import context
from .business_clinic_models import ClinicDoctor, ClinicDistrict, ClinicEvent, ClinicPolicy, ClinicRoom, ClinicSpecialty, ClinicTicket, ClinicWait
from .organization import schedule

O = OpenApiTypes.OBJECT
NON_BLOCKING = ("cancelled", "no_show")
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
DIR = {"specialties": ClinicSpecialty, "rooms": ClinicRoom, "districts": ClinicDistrict, "doctors": ClinicDoctor, "policies": ClinicPolicy}


class Strict(serializers.Serializer):
    def to_internal_value(self, data):
        if isinstance(data, dict) and set(data) - set(self.fields):
            raise ValidationError({"fields": "Переданы неподдерживаемые поля."})
        return super().to_internal_value(data)


class Label(Strict):
    name = serializers.CharField(max_length=100)


class RoomForm(Label):
    branchId = serializers.UUIDField()


class DistrictForm(RoomForm):
    coverage = serializers.CharField(max_length=240, allow_blank=True, required=False)


class DoctorForm(Label):
    specialtyId = serializers.UUIDField()
    roomId = serializers.UUIDField()
    districtId = serializers.UUIDField(allow_null=True, required=False)
    staffId = serializers.UUIDField(allow_null=True, required=False)
    hours = serializers.JSONField(validators=[schedule])
    active = serializers.BooleanField(default=True)


class PolicyForm(Strict):
    branchId = serializers.UUIDField()
    attachmentRequired = serializers.BooleanField(default=False)
    bookingNoticeMinutes = serializers.IntegerField(min_value=0, max_value=1440, default=0)
    confirmMinutes = serializers.IntegerField(min_value=5, max_value=30, default=15)


class OffsetTime(serializers.DateTimeField):
    def to_internal_value(self, value):
        if isinstance(value, str) and not re.search(r"(?:Z|[+-][0-9]{2}:[0-9]{2})$", value):
            raise ValidationError("Укажите дату и время с часовым смещением.")
        return super().to_internal_value(value)


class IssueForm(Strict):
    doctorId = serializers.UUIDField()
    startsAt = serializers.ListField(child=OffsetTime(), min_length=1, max_length=50)
    opensAt = OffsetTime()
    durationMinutes = serializers.IntegerField(min_value=5, max_value=120)


class RecordForm(Strict):
    contactId = serializers.UUIDField()
    attachmentChecked = serializers.BooleanField(default=False)


class MoveForm(Strict):
    ticketId = serializers.UUIDField()


class WaitingForm(RecordForm):
    specialtyId = serializers.UUIDField(allow_null=True, required=False)
    doctorId = serializers.UUIDField(allow_null=True, required=False)
    districtId = serializers.UUIDField(allow_null=True, required=False)
    startsAt = OffsetTime()
    endsAt = OffsetTime()
    consent = serializers.BooleanField()
    contactPreference = serializers.ChoiceField(choices=("sms", "callback"))
    priority = serializers.IntegerField(min_value=0, max_value=1, default=0)

    def validate(self, data):
        if not data["consent"]:
            raise ValidationError("Добавление возможно только с явного согласия пациента.")
        if bool(data.get("doctorId")) == bool(data.get("specialtyId")):
            raise ValidationError("Выберите врача или специальность.")
        now = timezone.now()
        if not (data["startsAt"] < data["endsAt"] and now < data["endsAt"] <= now + timedelta(days=14)
                and now - timedelta(minutes=5) <= data["startsAt"]):
            raise ValidationError("Укажите период ожидания в пределах ближайших 14 дней.")
        return data


def payload(kind, request, partial=False):
    form = kind(data=request.data, partial=partial)
    form.is_valid(raise_exception=True)
    return form.validated_data


def scoped(model, company, pk, **filters):
    if pk is None:
        return None
    row = model.objects.filter(company=company, pk=pk, **filters).first()
    if row is None:
        raise NotFound("Объект не найден.")
    return row


def gate(request, *, lock=True):
    c = context(request)
    s.demand(c, "edit_ops")
    if c.company.sphere not in ("clinic", "polyclinic"):
        raise NotFound("Модуль доступен медицинской организации.")
    if lock:
        c.company = m.Company.objects.select_for_update().get(pk=c.company.pk)
    return c


def key(value):
    return str(value) if value else None


def policy(company, branch_id):
    row = ClinicPolicy.objects.filter(company=company, branch_id=branch_id).first()
    return (row.attachment_required, row.booking_notice_minutes, row.confirm_minutes) if row else (False, 0, 15)


def event(company, kind, now, *, ticket=None, wait=None, delivery="not_applicable"):
    return ClinicEvent.objects.create(company=company, ticket=ticket, wait=wait, kind=kind, occurred_at=now, delivery=delivery)


class ClinicEventAdapter:
    """Internal event sink. Provider absence never becomes offered/sent delivery."""
    def offer(self, company, ticket, wait, now):
        return event(company, "waitlist.offer", now, ticket=ticket, wait=wait, delivery="recorded_no_provider")


EVENTS = ClinicEventAdapter()


def set_ticket(ticket, state, contact=None, checked=False):
    ticket.state, ticket.contact, ticket.attachment_checked = state, contact, checked
    ticket.save(update_fields=["state", "contact", "attachment_checked"])
    public = {
        "scheduled": "closed", "open": "open", "offered": "offered", "reserved": "taken", "confirmed": "taken",
        "withdrawn": "cancelled", "completed": "taken", "no_show": "taken",
    }
    m.Ticket.objects.filter(company=ticket.company, pk=ticket.ticket_id).update(
        status=public[state], contact_name="", contact_phone="",
    )
    calendar = {
        "scheduled": "blocked", "open": "blocked", "offered": "held", "reserved": "held",
        "confirmed": "booked", "withdrawn": "cancelled", "completed": "done", "no_show": "no_show",
    }
    m.Appointment.objects.filter(company=ticket.company, pk__in=[ticket.appointment_id, ticket.room_appointment_id]).update(status=calendar[state])


def candidates(target, now):
    doctor = target.doctor
    require_attachment, notice, _ = policy(target.company, doctor.room.branch_id)
    if target.ticket.starts_at <= now + timedelta(minutes=notice):
        return ClinicWait.objects.none()
    result = ClinicWait.objects.filter(
        Q(doctor=doctor) | Q(specialty=doctor.specialty), Q(district__isnull=True) | Q(district=doctor.district),
        company=target.company, wait__status="waiting", contact__isnull=False,
        starts_at__lte=target.ticket.starts_at, ends_at__gte=target.ticket.starts_at, ends_at__gt=now,
    )
    if require_attachment:
        result = result.filter(attachment_checked=True)
    return result.order_by("-priority", "created_at", "pk")


def offer(target, now, *, adapter=EVENTS):
    wait = candidates(target, now).select_related("wait").first()
    if not wait:
        return None
    _, _, minutes = policy(target.company, target.doctor.room.branch_id)
    wait.wait.status, wait.wait.ticket = "offered", target.ticket
    wait.wait.offered_at = now
    wait.wait.expires_at = min(now + timedelta(minutes=minutes), target.ticket.starts_at, wait.ends_at)
    wait.wait.save(update_fields=["status", "ticket", "offered_at", "expires_at"])
    set_ticket(target, "offered", wait.contact, wait.attachment_checked)
    adapter.offer(target.company, target, wait, now)
    return wait


def end_wait(wait, state, now, target=None):
    wait.wait.status = state
    wait.wait.save(update_fields=["status"])
    event(wait.company, "waitlist." + state, now, ticket=target, wait=wait)


def advance_locked(company, now, *, adapter=EVENTS):
    """Requires an active transaction with company lock; retries are idempotent."""
    for row in ClinicWait.objects.filter(company=company, wait__status="offered").filter(Q(wait__expires_at__lte=now) | Q(contact__isnull=True)).select_related("wait"):
        target = ClinicTicket.objects.filter(company=company, ticket_id=row.wait.ticket_id, state="offered").first()
        end_wait(row, "expired", now, target)
        if target:
            set_ticket(target, "open" if target.ticket.starts_at > now else "withdrawn")
            if target.state == "open":
                event(company, "ticket.opened", now, ticket=target)
    for row in ClinicWait.objects.filter(company=company, wait__status="waiting").filter(Q(ends_at__lte=now) | Q(contact__isnull=True)).select_related("wait"):
        end_wait(row, "expired", now)
    invalid_resources = Q(doctor__active=False) | Q(doctor__room__branch__archived_at__isnull=False)
    for target in ClinicTicket.objects.filter(invalid_resources, company=company, state__in=("open","scheduled","offered")):
        if target.state == "offered":
            entry = ClinicWait.objects.filter(company=company, wait__ticket=target.ticket, wait__status="offered").first()
            if entry:
                entry.wait.status = "waiting"
                entry.wait.ticket = None
                entry.wait.expires_at = None
                entry.wait.save(update_fields=["status","ticket","expires_at"])
                event(company, "waitlist.requeued", now, ticket=target, wait=entry)
        set_ticket(target, "withdrawn")
        event(company, "ticket.withdrawn", now, ticket=target)
    for target in ClinicTicket.objects.filter(company=company, state="reserved", ticket__starts_at__lte=now):
        set_ticket(target, "withdrawn")
        event(company, "ticket.reserve_expired", now, ticket=target)
    for target in ClinicTicket.objects.filter(company=company, state="scheduled", ticket__opens_at__lte=now).select_related("ticket"):
        set_ticket(target, "open" if target.ticket.starts_at > now else "withdrawn")
        event(company, "ticket.opened" if target.state == "open" else "ticket.withdrawn", now, ticket=target)
    for target in ClinicTicket.objects.filter(company=company, state="open", ticket__starts_at__lte=now).select_related("ticket"):
        set_ticket(target, "withdrawn")
        event(company, "ticket.withdrawn", now, ticket=target)
    for target in ClinicTicket.objects.filter(company=company, state="open", ticket__starts_at__gt=now).select_related("ticket", "doctor__room", "doctor__specialty").order_by("ticket__starts_at", "pk"):
        offer(target, now, adapter=adapter)


def check_window(doctor, start, end, zone):
    a, b = start.astimezone(zone), end.astimezone(zone)
    if a.date() != b.date():
        raise ValidationError("Талон должен целиком находиться в одном рабочем дне.")
    def fits(hours):
        intervals = hours.get(DAYS[a.weekday()], [])
        for span in intervals:
            pair = [span.get("start"), span.get("end")] if isinstance(span, dict) else span
            if isinstance(pair, (list, tuple)) and len(pair) == 2 and all(isinstance(t, str) for t in pair):
                if pair[0] <= a.strftime("%H:%M") and b.strftime("%H:%M") <= pair[1]:
                    return True
        return False
    if not fits(doctor.hours) or (doctor.room.branch.hours and not fits(doctor.room.branch.hours)):
        raise ValidationError("Время не входит в график врача или филиала.")


def directory_rows(company):
    return {
        "branches": [{"id": key(x.pk), "name": x.name} for x in m.Branch.objects.filter(company=company, archived_at__isnull=True).order_by("name")[:250]],
        "specialties": [{"id": key(x.pk), "name": x.name} for x in ClinicSpecialty.objects.filter(company=company).order_by("name")[:250]],
        "rooms": [{"id": key(x.pk), "name": x.name, "branchId": key(x.branch_id)} for x in ClinicRoom.objects.filter(company=company).order_by("name")[:250]],
        "districts": [{"id": key(x.pk), "name": x.name, "branchId": key(x.branch_id), "coverage": x.coverage} for x in ClinicDistrict.objects.filter(company=company).order_by("name")[:250]],
        "staff": [{"id": key(x.pk), "name": x.name, "branchId": key(x.branch_id)} for x in m.Staff.objects.filter(company=company, bookable=True).order_by("name")[:250]],
        "doctors": [{"id": key(x.pk), "name": x.name, "specialtyId": key(x.specialty_id), "roomId": key(x.room_id), "districtId": key(x.district_id), "staffId": key(x.resource.staff_id), "hours": x.hours, "active": x.active} for x in ClinicDoctor.objects.filter(company=company).select_related("resource").order_by("name")[:250]],
        "policies": [{"id": key(x.pk), "branchId": key(x.branch_id), "attachmentRequired": x.attachment_required, "bookingNoticeMinutes": x.booking_notice_minutes, "confirmMinutes": x.confirm_minutes} for x in ClinicPolicy.objects.filter(company=company).order_by("pk")[:250]],
    }


def ticket_json(row):
    return {"id": key(row.pk), "doctorId": key(row.doctor_id), "doctorName": row.doctor.name,
            "specialtyName": row.doctor.specialty.name, "room": row.doctor.room.name,
            "startsAt": row.ticket.starts_at, "endsAt": row.appointment.ends_at, "opensAt": row.ticket.opens_at,
            "state": row.state, "patientName": row.contact.name if row.contact_id else ""}


def wait_position(row):
    if row.wait.status == "offered":
        return 0
    if row.wait.status != "waiting":
        return None
    return 1 + ClinicWait.objects.filter(
        company=row.company, wait__status="waiting", doctor=row.doctor_id, specialty=row.specialty_id, district=row.district_id,
        starts_at__lt=row.ends_at, ends_at__gt=row.starts_at,
    ).filter(Q(priority__gt=row.priority) | Q(priority=row.priority, created_at__lt=row.created_at) |
             Q(priority=row.priority, created_at=row.created_at, pk__lt=row.pk)).count()


def wait_json(row):
    return {"id": key(row.pk), "name": row.contact.name if row.contact_id else "", "doctorId": key(row.doctor_id),
            "specialtyId": key(row.specialty_id), "districtId": key(row.district_id), "state": row.wait.status,
            "startsAt": row.starts_at, "endsAt": row.ends_at, "consentAt": row.consent_at, "priority": row.priority,
            "preference": row.contact_preference, "position": wait_position(row), "expiresAt": row.wait.expires_at}


TICKETS = ("ticket", "doctor__specialty", "doctor__room", "appointment", "contact")
WAITS = ("wait", "contact", "doctor", "specialty", "district")


class Overview(APIView):
    @extend_schema(responses=O)
    @transaction.atomic
    def get(self, request):
        c = gate(request)
        advance_locked(c.company, timezone.now())
        tickets = list(ClinicTicket.objects.filter(company=c.company).select_related(*TICKETS).order_by("-ticket__starts_at", "pk")[:250])
        waits = list(ClinicWait.objects.filter(company=c.company).select_related(*WAITS).order_by("-created_at", "pk")[:250])
        events = ClinicEvent.objects.filter(company=c.company).order_by("-occurred_at", "-pk")[:100]
        historical_tickets = m.Ticket.objects.filter(company=c.company, clinic__isnull=True)
        historical_waits = m.Waitlist.objects.filter(company=c.company, clinic__isnull=True)
        return Response({
            **directory_rows(c.company), "timezone": c.company.timezone,
            "tickets": [ticket_json(x) for x in tickets], "waiting": [wait_json(x) for x in waits],
            "events": [{"id": key(x.pk), "ticketId": key(x.ticket_id), "waitId": key(x.wait_id), "kind": x.kind,
                        "at": x.occurred_at, "delivery": x.delivery} for x in events],
            "legacyTickets": historical_tickets.count(), "legacyWaits": historical_waits.count(),
            "legacyTicketRows": [{"id": key(x.pk), "doctor": x.doctor, "specialty": x.specialty, "status": x.status, "startsAt": x.starts_at} for x in historical_tickets.order_by("-created_at")[:30]],
            "legacyWaitRows": list(historical_waits.order_by("-created_at").values("id", "scope", "position", "status")[:30]),
        })


class Patients(APIView):
    @extend_schema(responses=O)
    def get(self, request):
        c = gate(request, lock=False)
        term = request.query_params.get("search", "").strip()[:100]
        if len(term) < 2:
            return Response({"results": []})
        rows = m.Contact.objects.filter(company=c.company).filter(Q(name__icontains=term) | Q(phone__icontains=term)).order_by("name", "pk")
        return Response({"results": [{"id": key(x.pk), "name": x.name, "phoneEnding": (x.phone or "")[-4:]} for x in rows[:30]]})


def write_directory(c, section, data, existing=None):
    company = c.company
    if section == "specialties":
        values = data
    elif section in ("rooms", "districts", "policies"):
        branch = scoped(m.Branch, company, data.get("branchId") or (existing and existing.branch_id), archived_at__isnull=True)
        values = {"branch": branch}
        if section == "policies":
            values.update({b: data[a] for a, b in (("attachmentRequired","attachment_required"), ("bookingNoticeMinutes","booking_notice_minutes"), ("confirmMinutes","confirm_minutes")) if a in data})
        else:
            values.update({a: data[a] for a in ("name", "coverage") if a in data})
        if section == "rooms" and existing is None:
            values["resource"] = m.Resource.objects.create(company=company, branch=branch, kind="clinic_room", name=data["name"])
        elif existing and branch.pk != existing.branch_id:
            raise ValidationError("Для другого филиала создайте отдельную запись.")
    else:
        room = scoped(ClinicRoom, company, data.get("roomId") or (existing and existing.room_id))
        spec = scoped(ClinicSpecialty, company, data.get("specialtyId") or (existing and existing.specialty_id))
        district_id = data.get("districtId", existing and existing.district_id)
        district = scoped(ClinicDistrict, company, district_id, branch=room.branch) if district_id else None
        if room.branch.archived_at:
            raise ValidationError("Филиал архивирован.")
        staff_id = data.get("staffId", existing and existing.resource.staff_id)
        staff = scoped(m.Staff, company, staff_id, bookable=True, branch=room.branch) if staff_id else None
        if staff:
            used = ClinicDoctor.objects.filter(company=company, resource__staff=staff)
            if existing:
                used = used.exclude(pk=existing.pk)
            if used.exists():
                raise ValidationError("Этот сотрудник уже связан с другим справочником врача.")
        values = {"room": room, "specialty": spec, "district": district}
        values.update({a: data[a] for a in ("name", "hours", "active") if a in data})
        if existing is None:
            values["resource"] = m.Resource.objects.create(company=company, branch=room.branch, kind="clinic_doctor", name=data["name"], staff=staff)
        elif (existing.room_id != room.pk or existing.specialty_id != spec.pk or existing.district_id != (district and district.pk) or existing.resource.staff_id != (staff and staff.pk)) and ClinicTicket.objects.filter(company=company, doctor=existing).exists():
            raise ValidationError("Меняйте место или специальность в отдельной записи врача: к этой уже привязаны талоны.")
        elif existing.room.branch_id != room.branch_id:
            raise ValidationError("Для другого филиала создайте отдельную запись врача.")
        elif "staffId" in data:
            m.Resource.objects.filter(company=company, pk=existing.resource_id).update(staff=staff)
    if existing:
        for attr, value in values.items():
            setattr(existing, attr, value)
        existing.save(update_fields=list(values))
        if section in ("rooms", "doctors") and "name" in values:
            m.Resource.objects.filter(company=company, pk=existing.resource_id).update(name=values["name"])
        return existing
    return DIR[section].objects.create(company=company, **values)


class DirectoryBase(APIView):
    def write(self, request, section, pk=None):
        c = gate(request)
        form = {"specialties": Label, "rooms": RoomForm, "districts": DistrictForm, "doctors": DoctorForm,
                "policies": PolicyForm}.get(section)
        if not form:
            raise NotFound()
        row = write_directory(c, section, payload(form, request, partial=pk is not None),
                              scoped(DIR[section], c.company, pk))
        s.audit(c, "clinic.directory", row.pk, after={"section": section})
        return Response({"id": key(row.pk)}, status=200 if pk else 201)


class DirectoryCreate(DirectoryBase):
    @extend_schema(operation_id="clinic_directory_create", request=O, responses={201: O})
    @transaction.atomic
    def post(self, request, section):
        return self.write(request, section)


class DirectoryUpdate(DirectoryBase):
    @extend_schema(operation_id="clinic_directory_update", request=O, responses=O)
    @transaction.atomic
    def patch(self, request, section, pk):
        return self.write(request, section, pk)


class Issue(APIView):
    @extend_schema(operation_id="clinic_issue_tickets", request=IssueForm, responses={201: O})
    @transaction.atomic
    def post(self, request):
        c, now = gate(request), timezone.now()
        v = payload(IssueForm, request)
        d = scoped(ClinicDoctor, c.company, v["doctorId"], active=True, room__branch__archived_at__isnull=True)
        resources = [d.resource_id, d.room.resource_id]
        staff_id = d.resource.staff_id
        related_resources = Q(pk__in=resources)
        if staff_id:
            related_resources |= Q(staff_id=staff_id)
        blocked_resources = list(m.Resource.objects.select_for_update().filter(related_resources, company=c.company)
                                 .order_by("pk").values_list("pk", flat=True))
        created = []
        for start in sorted(v["startsAt"]):
            end = start + timedelta(minutes=v["durationMinutes"])
            if start <= now or start <= v["opensAt"] or start.second or start.microsecond:
                raise ValidationError("Талон должен открыться до времени приёма; время приёма — после текущего.")
            check_window(d, start, end, ZoneInfo(c.company.timezone))
            if m.Appointment.objects.filter(company=c.company, resource_id__in=blocked_resources,
                    starts_at__lt=end, ends_at__gt=start).exclude(status__in=NON_BLOCKING).exists():
                raise ValidationError("Врач или кабинет уже занят.")
            holds = [m.Appointment.objects.create(company=c.company, resource_id=rid, starts_at=start, ends_at=end, status="blocked") for rid in resources]
            legacy = m.Ticket.objects.create(company=c.company, doctor=d.name, specialty=d.specialty.name, starts_at=start, opens_at=v["opensAt"])
            managed = ClinicTicket.objects.create(company=c.company, ticket=legacy, doctor=d, appointment=holds[0], room_appointment=holds[1])
            event(c.company, "ticket.issued", now, ticket=managed)
            s.audit(c, "clinic.issue", managed.pk)
            created.append(managed)
        advance_locked(c.company, now)
        return Response({"tickets": [ticket_json(x) for x in ClinicTicket.objects.filter(company=c.company, pk__in=[x.pk for x in created]).select_related(*TICKETS).order_by("ticket__starts_at")]}, status=201)


def validate_direct(target, checked, now):
    attachment, notice, _ = policy(target.company, target.doctor.room.branch_id)
    if target.state != "open" or target.ticket.starts_at <= now + timedelta(minutes=notice):
        raise ValidationError("Талон недоступен для выдачи.")
    if attachment and not checked:
        raise ValidationError("Проверьте прикрепление до выдачи талона.")


class TicketAction(APIView):
    @extend_schema(operation_id="clinic_ticket_transition", request=O, responses=O)
    @transaction.atomic
    def post(self, request, pk, action):
        c, now = gate(request), timezone.now()
        # Refresh before processing. If validation rolls back this transaction,
        # the state is still recoverable by the next authorized read or worker.
        advance_locked(c.company, now)
        target = scoped(ClinicTicket, c.company, pk)
        before = target.state
        if action == "reserve":
            v = payload(RecordForm, request)
            validate_direct(target, v["attachmentChecked"], now)
            contact = scoped(m.Contact, c.company, v["contactId"])
            set_ticket(target, "reserved", contact, v["attachmentChecked"])
        elif action == "confirm" and before == "reserved" and target.contact and target.ticket.starts_at > now:
            set_ticket(target, "confirmed", target.contact, target.attachment_checked)
        elif action in ("release", "move", "withdraw") and before in ("reserved", "confirmed", "offered", "open", "scheduled"):
            if action in ("release", "move") and before not in ("reserved", "confirmed"):
                raise ValidationError("Для отмены предложения используйте лист ожидания.")
            if action == "move":
                dest = scoped(ClinicTicket, c.company, payload(MoveForm, request)["ticketId"])
                if dest.doctor_id != target.doctor_id:
                    raise ValidationError("Перенос доступен только к тому же врачу.")
                validate_direct(dest, target.attachment_checked, now)
                set_ticket(dest, before, target.contact, target.attachment_checked)
                event(c.company, "ticket.moved_in", now, ticket=dest)
            if before == "offered":
                waiting = ClinicWait.objects.filter(company=c.company, wait__ticket=target.ticket, wait__status="offered").first()
                if waiting:
                    end_wait(waiting, "declined", now, target)
            set_ticket(target, "withdrawn" if action == "withdraw" or target.ticket.starts_at <= now else "open")
        elif action in ("complete", "no-show") and before == "confirmed" and target.ticket.starts_at <= now:
            set_ticket(target, "completed" if action == "complete" else "no_show", target.contact, target.attachment_checked)
        else:
            raise ValidationError("Этот переход недоступен для талона.")
        event(c.company, "ticket." + action, now, ticket=target)
        s.audit(c, "clinic.ticket_" + action, target.pk, before={"state": before}, after={"state": target.state})
        advance_locked(c.company, now)
        return Response(ticket_json(ClinicTicket.objects.select_related(*TICKETS).get(company=c.company, pk=pk)))


def join_wait_locked(c, v, now):
    """Caller holds the company scheduling lock, validates input and checks edit_ops."""
    doctor = scoped(ClinicDoctor, c.company, v.get("doctorId"), active=True)
    spec = scoped(ClinicSpecialty, c.company, v.get("specialtyId"))
    district = scoped(ClinicDistrict, c.company, v.get("districtId"), branch__archived_at__isnull=True)
    if doctor and district and doctor.district_id != district.pk:
        raise ValidationError("Врач не относится к выбранному участку.")
    contact = scoped(m.Contact, c.company, v["contactId"])
    if not contact.phone:
        raise ValidationError("Добавьте номер для связи в карточке контакта.")
    active = ClinicWait.objects.filter(company=c.company, contact=contact, wait__status__in=("waiting", "offered"))
    if active.exists():
        # A delayed worker must not force the patient to refresh the overview.
        # Expire the old intent and offer its slot to existing candidates first.
        advance_locked(c.company, now)
        if active.exists():
            raise ValidationError("У пациента уже есть активная запись в листе.")
    # Legacy columns are intentionally not an additional source of patient identifiers.
    suffix = hashlib.sha256(str(contact.pk).encode()).hexdigest()[:20]
    row = m.Waitlist.objects.create(company=c.company, scope="clinic:" + str((doctor or spec).pk), contact_name="",
                                    contact_phone=suffix, position=0)
    wait = ClinicWait.objects.create(company=c.company, wait=row, doctor=doctor, specialty=spec, contact=contact,
                contact_key=contact.pk, district=district, consent_at=now, created_at=now, starts_at=v["startsAt"], ends_at=v["endsAt"],
                priority=v["priority"], contact_preference=v["contactPreference"], attachment_checked=v["attachmentChecked"])
    event(c.company, "waitlist.join", now, wait=wait)
    s.audit(c, "clinic.waitlist_join", wait.pk, after={"consentRecorded": True})
    advance_locked(c.company, now)
    return ClinicWait.objects.select_related(*WAITS).get(company=c.company, pk=wait.pk)


class JoinWait(APIView):
    @extend_schema(operation_id="clinic_wait_join", request=WaitingForm, responses={201: O})
    @transaction.atomic
    def post(self, request):
        c, now = gate(request), timezone.now()
        v = payload(WaitingForm, request)
        return Response(wait_json(join_wait_locked(c, v, now)), status=201)


class WaitAction(APIView):
    @extend_schema(operation_id="clinic_wait_transition", request=None, responses=O)
    @transaction.atomic
    def post(self, request, pk, action):
        c, now = gate(request), timezone.now()
        advance_locked(c.company, now)
        waiting = scoped(ClinicWait, c.company, pk)
        before = waiting.wait.status
        target = ClinicTicket.objects.filter(company=c.company, ticket_id=waiting.wait.ticket_id, state="offered").first()
        if action == "accept" and before == "offered" and target and waiting.contact and waiting.wait.expires_at > now:
            set_ticket(target, "confirmed", waiting.contact, waiting.attachment_checked)
            end_wait(waiting, "accepted", now, target)
        elif action in ("decline", "remove") and (before == "offered" or action == "remove" and before == "waiting"):
            end_wait(waiting, "declined" if action == "decline" else "removed", now, target)
            if target:
                set_ticket(target, "open" if target.ticket.starts_at > now else "withdrawn")
        else:
            raise ValidationError("Этот переход недоступен для ожидания.")
        s.audit(c, "clinic.waitlist_" + action, waiting.pk)
        advance_locked(c.company, now)
        return Response(wait_json(waiting))
