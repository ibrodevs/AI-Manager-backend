"""Version-one narrowly scoped CRM and scheduling functions for the AI gateway."""
from dataclasses import dataclass
from typing import Any

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError

from .. import business_calendar as cal, business_clinic as clinic, business_crm as crm, models as m, services as svc
from ..business_clinic_models import ClinicWait
from ..organization import StrictSerializer
from .types import Context, Operation


class CustomerQuery(StrictSerializer):
    contactId = serializers.UUIDField(required=False)


class NewCustomer(StrictSerializer):
    name = serializers.CharField(max_length=100)
    phone = serializers.CharField(max_length=32, required=False)
    email = serializers.EmailField(max_length=254, required=False)


class CustomerResult(serializers.Serializer):
    contactId = serializers.UUIDField(allow_null=True)
    found = serializers.BooleanField()
    created = serializers.BooleanField()


class NewLead(CustomerQuery):
    title = serializers.CharField(max_length=200)
    type = serializers.ChoiceField(choices=crm.LEAD_TYPES, default="other")
    priority = serializers.ChoiceField(choices=("normal", "urgent"), default="normal")


class LeadUpdate(StrictSerializer):
    leadId = serializers.UUIDField()
    status = serializers.ChoiceField(choices=tuple(crm.STAGES))


class LeadResult(serializers.Serializer):
    leadId = serializers.UUIDField()
    number = serializers.IntegerField()
    status = serializers.ChoiceField(choices=tuple(crm.STAGES))
    created = serializers.BooleanField()


class BookingQuery(StrictSerializer):
    bookingId = serializers.UUIDField()


class SlotSelection(StrictSerializer):
    startsAt = clinic.OffsetTime()
    resourceId = serializers.UUIDField()
    serviceId = serializers.UUIDField()


class NewBooking(SlotSelection, CustomerQuery):
    leadId = serializers.UUIDField(required=False)


class BookingMove(BookingQuery):
    startsAt = clinic.OffsetTime()
    resourceId = serializers.UUIDField(required=False)
    serviceId = serializers.UUIDField(required=False)


class BookingResult(serializers.Serializer):
    bookingId = serializers.UUIDField()
    startsAt = serializers.DateTimeField()
    endsAt = serializers.DateTimeField()
    status = serializers.CharField()
    resourceId = serializers.UUIDField()
    serviceId = serializers.UUIDField(allow_null=True)


class AvailableSlot(serializers.Serializer):
    startsAt = serializers.DateTimeField()
    endsAt = serializers.DateTimeField()


class AvailabilityResult(serializers.Serializer):
    timezone = serializers.CharField()
    configured = serializers.BooleanField()
    slots = AvailableSlot(many=True)


class JoinWait(CustomerQuery):
    specialtyId = serializers.UUIDField(required=False)
    doctorId = serializers.UUIDField(required=False)
    districtId = serializers.UUIDField(required=False)
    startsAt = clinic.OffsetTime()
    endsAt = clinic.OffsetTime()
    consent = serializers.BooleanField()
    contactPreference = serializers.ChoiceField(choices=("sms", "callback"))


class WaitQuery(StrictSerializer):
    waitlistId = serializers.UUIDField()


class WaitResult(serializers.Serializer):
    waitlistId = serializers.UUIDField()
    state = serializers.CharField()
    position = serializers.IntegerField(allow_null=True)
    expiresAt = serializers.DateTimeField(allow_null=True)


@dataclass
class DomainContext:
    # Shape expected by existing human business functions. It is constructed
    # only from the authenticated gateway context, never from operation input.
    company: Any
    user: Any
    member: Any
    META: dict


def _scope(ctx: Context, *, write=False, clinic_only=False):
    c = DomainContext(ctx.company, ctx.actor, ctx.membership, {})
    if (not c.user or not c.member or c.member.user_id != c.user.pk
            or c.member.company_id != c.company.pk
            or c.member.disabled_at or c.member.removed_at):
        raise NotFound()
    c.member = m.Membership.objects.filter(pk=c.member.pk, company=c.company, user=c.user, user__is_active=True,
                                          disabled_at__isnull=True, removed_at__isnull=True).first()
    if c.member is None:
        raise NotFound()
    svc.demand(c, "edit_ops" if clinic_only else "ops")
    companies = m.Company.objects.filter(pk=c.company.pk, archived_at__isnull=True).exclude(status__in=("closed", "suspended"))
    c.company = (companies.select_for_update() if write else companies).first()
    if c.company is None or (clinic_only and c.company.sphere not in ("clinic", "polyclinic")):
        raise NotFound()
    rows = svc.rows(c, m.Conversation).filter(pk=ctx.conversation.pk)
    if write:
        rows = rows.select_for_update(of=("self",))
    conversation = rows.first()
    if conversation is None:
        raise NotFound()
    return c, conversation


def _contact(c, conversation, explicit=None):
    if not conversation.contact_id or (explicit and explicit != conversation.contact_id):
        raise NotFound()
    return crm.contact_for(c, conversation.contact_id)


def _lead(c, conversation, pk=None, *, lock=False):
    q = crm.leads(c).filter(source="chat", source_id=conversation.pk)
    if pk:
        q = q.filter(pk=pk)
    row = q.order_by("-created_at", "pk").first()
    if row is None:
        raise NotFound()
    row = crm.lead_for(c, row.pk, lock=lock)
    if row.contact_id != conversation.contact_id:
        raise NotFound()
    return row


def _lead_result(c, row, created=False):
    return {"leadId": row.pk, "number": row.number, "status": crm.stage(c, row), "created": created}


def find_customer(ctx, data):
    c, conv = _scope(ctx)
    if not conv.contact_id and not data.get("contactId"):
        return {"contactId": None, "found": False, "created": False}
    row = _contact(c, conv, data.get("contactId"))
    return {"contactId": row.pk, "found": True, "created": False}


@transaction.atomic
def create_customer(ctx, data):
    c, conv = _scope(ctx, write=True)
    if conv.contact_id:
        row = _contact(c, conv)
        return {"contactId": row.pk, "found": True, "created": False}
    values = crm.prepare(crm.CRMContactInput, {**data, "source": "external"})
    try:
        with transaction.atomic():
            row = crm.save_contact(c, values)
    except (crm.Conflict, NotFound) as exc:
        # The same response irrespective of an existing record's visibility;
        # neither lookup by user-provided phone nor attaching it is allowed.
        raise ValidationError("Не удалось создать контакт. Передайте обращение сотруднику.") from exc
    except IntegrityError as exc:
        if getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None) != "contact_phone_company":
            raise
        raise ValidationError("Не удалось создать контакт. Передайте обращение сотруднику.") from exc
    conv.contact = row
    conv.save(update_fields=["contact"])
    svc.audit(c, "contact.create", row.pk, after={"module": "gateway", "conversationId": str(conv.pk)})
    return {"contactId": row.pk, "found": True, "created": True}


@transaction.atomic
def create_lead(ctx, data):
    c, conv = _scope(ctx, write=True)
    contact = _contact(c, conv, data.get("contactId"))
    linked = crm.leads(c).filter(source="chat", source_id=conv.pk)
    if linked.exists():
        return _lead_result(c, _lead(c, conv))
    # A staff user cannot create a parallel lead for a conversation already
    # owned by another authorized assignee.
    if m.Lead.objects.filter(company=c.company, source="chat", source_id=conv.pk).exists():
        raise NotFound()
    row = svc.new_lead(c, {"title": data["title"], "type": data["type"], "priority": data["priority"],
        "contactId": str(contact.pk), "channel": conv.channel}, "chat", conv.pk, staff_chat=True)
    return _lead_result(c, row, True)


@transaction.atomic
def update_lead(ctx, data):
    c, conv = _scope(ctx, write=True)
    row = _lead(c, conv, data["leadId"], lock=True)
    if crm.stage(c, row) != data["status"]:
        row = crm.apply_lead(c, row, {"status": data["status"]})
    return _lead_result(c, row)


def get_available_slots(ctx, data):
    c, _ = _scope(ctx)
    result = cal.slots_for(c, data)
    return {**result, "slots": [
        {"startsAt": x["startsAt"], "endsAt": x["endsAt"]} for x in result["slots"] if x["available"]
    ]}


def _booking_result(row):
    return {"bookingId": row.pk, **cal.booking_snapshot(row)}


def _booking(c, conversation, pk):
    contact = _contact(c, conversation)
    # Require the canonical booking-to-lead relationship, not a matching
    # customer alone. No access to this customer's unrelated bookings.
    leads = crm.leads(c).filter(source="chat", source_id=conversation.pk, contact=contact)
    row = svc.rows(c, m.Appointment).filter(pk=pk, lead_id__in=leads.values("pk"), contact=contact).first()
    if row is None or row.status == "blocked":
        raise NotFound()
    return row


@transaction.atomic
def create_booking(ctx, data):
    c, conv = _scope(ctx, write=True)
    contact = _contact(c, conv, data.get("contactId"))
    lead = _lead(c, conv, data.get("leadId"))
    row = cal.store_booking(c, {"resourceId": data["resourceId"], "serviceId": data["serviceId"],
        "startsAt": data["startsAt"].isoformat(), "contactId": contact.pk, "leadId": lead.pk})
    return _booking_result(row)


@transaction.atomic
def cancel_booking(ctx, data):
    c, conv = _scope(ctx, write=True)
    row = _booking(c, conv, data["bookingId"])
    return _booking_result(cal.set_status(c, row.pk, "cancelled"))


@transaction.atomic
def reschedule_booking(ctx, data):
    c, conv = _scope(ctx, write=True)
    row = _booking(c, conv, data["bookingId"])
    values = {k:data[k] for k in ("resourceId", "serviceId") if k in data}
    values["startsAt"] = data["startsAt"].isoformat()
    return _booking_result(cal.store_booking(c, values, row.pk))


def _wait_result(row):
    return {"waitlistId": row.pk, "state": row.wait.status, "position": clinic.wait_position(row), "expiresAt": row.wait.expires_at}


@transaction.atomic
def add_to_waitlist(ctx, data):
    c, conv = _scope(ctx, write=True, clinic_only=True)
    contact = _contact(c, conv, data.get("contactId"))
    values = {**data, "contactId": str(contact.pk), "startsAt": data["startsAt"].isoformat(), "endsAt": data["endsAt"].isoformat()}
    checked = cal.checked(clinic.WaitingForm, values)
    return _wait_result(clinic.join_wait_locked(c, checked, timezone.now()))


def get_waitlist_status(ctx, data):
    c, conv = _scope(ctx, clinic_only=True)
    contact = _contact(c, conv)
    row = ClinicWait.objects.select_related("wait").filter(company=c.company, pk=data["waitlistId"], contact=contact).first()
    if row is None:
        raise NotFound()
    return _wait_result(row)


OPERATIONS = {
    "find_customer": Operation(CustomerQuery, CustomerResult, find_customer, capability="crm"),
    "create_customer": Operation(NewCustomer, CustomerResult, create_customer, mutates=True, capability="crm"),
    "create_lead": Operation(NewLead, LeadResult, create_lead, mutates=True, capability="crm"),
    "update_lead": Operation(LeadUpdate, LeadResult, update_lead, mutates=True, capability="crm"),
    "get_available_slots": Operation(cal.SlotInput, AvailabilityResult, get_available_slots, capability="calendar"),
    "create_booking": Operation(NewBooking, BookingResult, create_booking, mutates=True, capability="calendar"),
    "cancel_booking": Operation(BookingQuery, BookingResult, cancel_booking, mutates=True, capability="calendar"),
    "reschedule_booking": Operation(BookingMove, BookingResult, reschedule_booking, mutates=True, capability="calendar"),
    "add_to_waitlist": Operation(JoinWait, WaitResult, add_to_waitlist, mutates=True, capability="clinic"),
    "get_waitlist_status": Operation(WaitQuery, WaitResult, get_waitlist_status, capability="clinic"),
}
