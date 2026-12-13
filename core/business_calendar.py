"""Tenant calendar API and shared scheduling guards; timestamps are UTC instants."""
from datetime import datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.apps import apps
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from . import models as m, services as s
from .organization import StrictSerializer, schedule as validate_schedule
from .serializers import serialize


WEEK = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
STEP = 15
FINAL = {"cancelled", "done", "no_show"}
NOT_OCCUPYING = ("cancelled", "no_show")
UTC = dt_timezone.utc


class SlotUnavailable(APIException):
    status_code = 409
    default_code = "slot_unavailable"
    default_detail = "Слот уже занят. Выберите другое время."


class BookingChanged(APIException):
    status_code = 409
    default_code = "booking_changed"
    default_detail = "Запись изменилась. Обновите календарь и проверьте её ещё раз."


def activate(request):
    from .api import context
    ctx = context(request)
    s.demand(ctx, "ops")
    return ctx


def lock_company(ctx):
    """One lock order for bookings, scheduling edits and clinic slot issuance."""
    return m.Company.objects.select_for_update().get(pk=ctx.company.pk)


def lock_resources(ctx, resource_ids):
    ids = set(resource_ids)
    result = {r.pk: r for r in m.Resource.objects.select_for_update()
              .filter(company=ctx.company, pk__in=ids).order_by("pk")}
    if set(result) != ids:
        raise NotFound("Ресурс не найден.")
    return result


def resource_rows(ctx):
    qs = m.Resource.objects.filter(company=ctx.company).filter(
        Q(branch__isnull=True) | Q(branch__archived_at__isnull=True)
    ).select_related("branch", "staff")
    if ctx.member.role == "staff":
        assigned = m.Appointment.objects.filter(
            company=ctx.company, lead__assignee=ctx.user
        ).values_list("resource_id", flat=True)
        qs = qs.filter(Q(branch_id__in=ctx.member.branch_ids) | Q(pk__in=assigned))
    return qs


def resource_for(ctx, pk):
    try:
        return resource_rows(ctx).get(pk=pk)
    except (m.Resource.DoesNotExist, ValueError, TypeError):
        raise NotFound("Ресурс не найден.") from None


def zone_for(ctx):
    try:
        return ZoneInfo(ctx.company.timezone)
    except ZoneInfoNotFoundError:
        raise ValidationError({"timezone": "Укажите часовой пояс компании."}) from None


def day_windows(pattern, day):
    if not isinstance(pattern, dict):
        return []
    raw = pattern.get(WEEK[day.weekday()], [])
    try:
        parsed = []
        if not isinstance(raw, list):
            return parsed
        for span in raw:
            # Historical questionnaire/demo schedules used [start, end];
            # typed org schedules store the equivalent {start, end}.
            if isinstance(span, dict):
                left, right = span["start"], span["end"]
            elif isinstance(span, (list, tuple)) and len(span) == 2:
                left, right = span
            else:
                return []
            a, b = time.fromisoformat(left), time.fromisoformat(right)
            if a.tzinfo is not None or b.tzinfo is not None or a >= b:
                return []
            parsed.append((a, b))
        return parsed
    except (ValueError, TypeError, KeyError):
        # Historical invalid data must not open a shift.
        return []


def policy(ctx):
    return m.CalendarPolicy.objects.filter(company=ctx.company).first() or m.CalendarPolicy()


def week_patterns(ctx, resource):
    return [item for item in (ctx.company.hours, resource.branch.hours if resource.branch else {},
                              resource.staff.hours if resource.staff else {}) if item]


def schedule_sources(ctx, resource):
    if resource.kind in {"clinic_doctor", "clinic_room"}:
        raise ValidationError({"resourceId": "Используйте запись в разделе талонов поликлиники."})
    if resource.branch_id is None and resource.staff and resource.staff.branch_id:
        raise ValidationError({"resourceId": "Привяжите ресурс специалиста к его филиалу."})
    if resource.branch and resource.branch.archived_at:
        raise ValidationError({"resourceId": "Филиал архивирован."})
    if resource.staff and (not resource.staff.bookable or
                           (resource.staff.branch_id and resource.staff.branch_id != resource.branch_id)):
        raise ValidationError({"resourceId": "Специалист недоступен в этом филиале."})
    return (
        ("company", ctx.company.hours),
        ("branch", resource.branch.hours if resource.branch else {}),
        ("resource", resource.staff.hours if resource.staff else {}),
    )


def exception_rows(ctx, resource, day):
    scope = Q(resource=resource)
    if resource.branch_id:
        scope |= Q(branch_id=resource.branch_id)
    return {("resource" if item.resource_id else "branch"): item
            for item in m.CalendarException.objects.filter(scope, company=ctx.company, day=day)}


def covers(windows, start, end):
    return any(begin <= start and end <= finish for begin, finish in windows)


def get_window_context(ctx, resource, day):
    src = schedule_sources(ctx, resource)
    ex = exception_rows(ctx, resource, day)
    windows = []
    for scope, pattern in src:
        if scope in ex:
            converted = [(time.fromisoformat(x["start"]), time.fromisoformat(x["end"])) for x in ex[scope].windows]
            windows.append(converted)
        elif pattern:
            windows.append(day_windows(pattern, day))
    return windows


def fits_windows(zone, windows, start, end):
    # Use instants for duration; wall-time limits for the company. A civil shift
    # may cross a DST fold, but a booking may not jump into/out of an exception.
    left, right = start.astimezone(zone), end.astimezone(zone)
    return (
        left.date() == right.date()
        and right.time() > left.time()
        and all(covers(window, left.time(), right.time()) for window in windows)
    )


def ensure_window(ctx, resource, start, end, *, strict=True):
    z = zone_for(ctx)
    bounds = get_window_context(ctx, resource, start.astimezone(z).date())
    if (strict and not bounds) or (bounds and not fits_windows(z, bounds, start, end)):
        raise ValidationError({"startsAt": "Время вне расписания, в перерыве или исключении."})


def related_resources(ctx, resource):
    items = m.Resource.objects.filter(company=ctx.company)
    predicate = Q(pk=resource.pk)
    if resource.staff_id:
        predicate |= Q(staff_id=resource.staff_id)
    return items.filter(predicate).values_list("pk", flat=True)


def busy_rows(ctx, resource, span_a, span_b, skip=None):
    occupied = m.Appointment.objects.filter(
        company=ctx.company, resource_id__in=related_resources(ctx, resource),
        starts_at__lt=span_b, ends_at__gt=span_a
    ).exclude(status__in=NOT_OCCUPYING)
    if skip:
        occupied = occupied.exclude(pk=skip)
    return occupied


def permitted_service(ctx, resource, service):
    if not service.active or not service.duration_min or not 1 <= service.duration_min <= 720:
        raise ValidationError({"serviceId": "Укажите активную услугу с длительностью от 1 до 720 минут."})
    if service.branch_ids and str(resource.branch_id) not in service.branch_ids:
        raise ValidationError({"serviceId": "Услуга не предоставляется в этом филиале."})
    if service.staff_ids and str(resource.staff_id) not in service.staff_ids:
        raise ValidationError({"serviceId": "Специалист не оказывает эту услугу."})
    if resource.staff and resource.staff.service_ids and str(service.pk) not in resource.staff.service_ids:
        raise ValidationError({"serviceId": "Услуга не назначена специалисту."})


def aware_quarter(value, z):
    try:
        instant = parse_datetime(value) if isinstance(value, str) else None
    except ValueError:
        instant = None
    if instant is None or timezone.is_naive(instant):
        raise ValidationError({"startsAt": "Укажите время ISO 8601 с часовым поясом."})
    wall = instant.astimezone(z)
    if wall.minute % STEP or wall.second or wall.microsecond:
        raise ValidationError({"startsAt": "Локальный шаг начала записи — 15 минут."})
    return instant.astimezone(UTC)


def clinic_managed(ctx, appointment):
    try:
        Ticket = apps.get_model("core", "ClinicTicket")
    except LookupError:
        return False
    names = {field.name for field in Ticket._meta.get_fields()}
    query = Q()
    if "appointment" in names:
        query |= Q(appointment_id=appointment.pk)
    if "room_appointment" in names:
        query |= Q(room_appointment_id=appointment.pk)
    return bool(query) and Ticket.objects.filter(query, company=ctx.company).exists()


def booking_snapshot(booking):
    if not booking:
        return None
    return {
        "resourceId": str(booking.resource_id), "serviceId": str(booking.service_id) if booking.service_id else None,
        "startsAt": booking.starts_at.isoformat(), "endsAt": booking.ends_at.isoformat(),
        "status": booking.status,
    }


def trace_booking_edit(ctx, booking, before, changes):
    if before is None:
        trace(ctx, "created", booking)
    elif changes:
        moved = changes.intersection({"resourceId", "startsAt", "endsAt"})
        trace(ctx, "moved" if moved else "updated", booking, before, changes=changes)


def trace(ctx, action, booking, before=None, *, changes=None):
    after = booking_snapshot(booking)
    if changes:
        after["fields"] = sorted(changes)
    audit = s.audit(ctx, f"calendar.{action}", booking.pk, before, after)
    event = {"created":"booking.created", "cancelled":"booking.cancelled", "moved":"booking.rescheduled"}.get(action)
    if event:
        from core.gateway6.events import domain_emit
        domain_emit(ctx.company.pk, event, booking.pk, key=audit.pk, occurred_at=audit.created_at)
        if action in ("cancelled","moved") and before and before.get("status") not in NOT_OCCUPYING:
            domain_emit(ctx.company.pk, "slot.released", booking.pk, key=audit.pk, occurred_at=audit.created_at)
    # The appointment signal already queues the lifecycle notifications.
    # Keep local receipts for other staff actions (confirmation, edit, etc.)
    # but apply the same profile and in-app channel preferences to them.
    if event and (booking.status in ("booked", "held") or action == "cancelled"):
        return
    from .communications.notifications import allowed
    if ctx.user and allowed(ctx.member, "calendar", "in_app"):
        m.Notification.objects.create(
            company=ctx.company, user=ctx.user, kind="calendar",
            title={"created": "Запись создана", "moved": "Запись перенесена", "updated": "Запись обновлена",
                   "booked": "Запись подтверждена"}.get(action, "Статус записи изменён"),
            href="/app/calendar",
        )


def claim(ctx, resource, start, end, appointment=None, *, strict=True):
    p = policy(ctx)
    before = timedelta(minutes=p.buffer_before_min)
    after = timedelta(minutes=p.buffer_after_min)
    ensure_window(ctx, resource, start - before, end + after, strict=strict)
    if busy_rows(ctx, resource, start - before - after, end + before + after,
                 appointment.pk if appointment else None).exists():
        raise SlotUnavailable()


def transition_rules(ctx, appointment, *, action):
    if clinic_managed(ctx, appointment):
        raise ValidationError("Управляйте клинической записью через раздел талонов.")
    if appointment.status in FINAL:
        raise ValidationError("Эту запись нельзя изменить.")
    p = policy(ctx)
    if action in {"move", "cancel"} and appointment.status != "blocked" and (
        appointment.starts_at <= timezone.now() + timedelta(minutes=p.change_notice_min)
    ):
        raise ValidationError("Истёк срок переноса или отмены записи.")


class SlotInput(StrictSerializer):
    resourceId = serializers.UUIDField()
    serviceId = serializers.UUIDField()
    date = serializers.DateField()


class SlotResult(serializers.Serializer):
    startsAt = serializers.DateTimeField()
    endsAt = serializers.DateTimeField()
    available = serializers.BooleanField()
    reason = serializers.CharField(allow_blank=True)


class SlotsResult(serializers.Serializer):
    timezone = serializers.CharField()
    configured = serializers.BooleanField()
    slots = SlotResult(many=True)


class BookingQuery(StrictSerializer):
    date = serializers.DateField()
    endDate = serializers.DateField(required=False)
    resourceId = serializers.UUIDField(required=False)
    serviceId = serializers.UUIDField(required=False)
    branchId = serializers.UUIDField(required=False)


class BookingInput(StrictSerializer):
    resourceId = serializers.UUIDField(required=False)
    serviceId = serializers.UUIDField(required=False)
    contactId = serializers.UUIDField(required=False)
    leadId = serializers.UUIDField(required=False)
    startsAt = serializers.CharField(max_length=40, required=False)
    note = serializers.CharField(max_length=500, allow_blank=True, required=False)


class ResourceInput(StrictSerializer):
    name = serializers.CharField(max_length=100)
    kind = serializers.ChoiceField(choices=("staff", "room", "box", "equipment"))
    branchId = serializers.UUIDField(required=False)
    staffId = serializers.UUIDField(required=False)


class BookingInstant(serializers.DateTimeField):
    def enforce_timezone(self, value):
        if timezone.is_naive(value):
            raise ValidationError("Укажите время ISO 8601 с часовым поясом.")
        return super().enforce_timezone(value)


class ExpectedBooking(StrictSerializer):
    """The reviewed slot and links, not a copy of the customer or appointment notes."""
    status = serializers.ChoiceField(choices=m.Appointment._meta.get_field("status").choices)
    startsAt = BookingInstant(source="starts_at", default_timezone=UTC)
    endsAt = BookingInstant(source="ends_at", default_timezone=UTC)
    resourceId = serializers.UUIDField(source="resource_id")
    serviceId = serializers.UUIDField(source="service_id", allow_null=True)
    contactId = serializers.UUIDField(source="contact_id", allow_null=True)
    leadId = serializers.UUIDField(source="lead_id", allow_null=True)


class BookingState(StrictSerializer):
    status = serializers.ChoiceField(choices=["booked", "cancelled", "done", "no_show"])
    expected = ExpectedBooking(required=False)

    def validate(self, attrs):
        # DRF's HTML parser can skip a scalar submitted for an optional nested object.
        if "expected" in self.initial_data and "expected" not in attrs:
            raise ValidationError({"expected": "Передайте снимок записи в формате JSON."})
        return attrs


class ExceptionInput(StrictSerializer):
    resourceId = serializers.UUIDField(required=False)
    branchId = serializers.UUIDField(required=False)
    date = serializers.DateField()
    windows = serializers.JSONField()
    label = serializers.CharField(max_length=100, required=False, allow_blank=True)

    def validate(self, attrs):
        if ("resourceId" in attrs) == ("branchId" in attrs):
            raise ValidationError("Выберите ресурс или филиал.")
        validate_schedule({"mon": attrs["windows"]})
        return attrs


class ScheduleInput(StrictSerializer):
    hours = serializers.JSONField(validators=[validate_schedule])


class PolicyInput(StrictSerializer):
    bufferBeforeMin = serializers.IntegerField(min_value=0, max_value=120)
    bufferAfterMin = serializers.IntegerField(min_value=0, max_value=120)
    changeNoticeMin = serializers.IntegerField(min_value=0, max_value=1440)


def checked(form, data):
    serializer = form(data=data)
    serializer.is_valid(raise_exception=True)
    return serializer.validated_data


def booking_row(ctx, pk, *, lock=False):
    rows = s.rows(ctx, m.Appointment)
    if lock:
        rows = rows.select_for_update(of=("self",))
    return get_object_or_404(rows, pk=pk)


def choose(ctx, data, name, model, current=None):
    if name in data:
        return s.obj(ctx, model, data[name])
    if current:
        return get_object_or_404(model.objects.filter(company=ctx.company), pk=current)
    raise ValidationError({name: "Обязательное поле."})


@transaction.atomic
def store_booking(ctx, data, pk=None):
    ctx.company = lock_company(ctx)
    booking = booking_row(ctx, pk, lock=True) if pk else None
    prev = booking_snapshot(booking)
    if booking and booking.status == "blocked":
        raise ValidationError("Это техническая блокировка, не запись клиента.")
    lead = None
    if "leadId" in data or (booking and booking.lead_id):
        lead = choose(ctx, data, "leadId", m.Lead, booking.lead_id if booking else None)
    if ctx.member.role == "staff" and (not lead or lead.assignee_id != ctx.user.pk):
        raise PermissionDenied("Сотрудник может менять только собственные записи по назначенным заявкам.")
    resource = resource_for(ctx, data.get("resourceId", booking.resource_id if booking else None))
    lock_resources(ctx, {resource.pk, *([booking.resource_id] if booking else [])})
    service = choose(ctx, data, "serviceId", m.Service, booking.service_id if booking else None)
    if ctx.member.role == "staff" and ctx.member.service_ids and str(service.pk) not in ctx.member.service_ids:
        raise PermissionDenied("Услуга не назначена сотруднику.")
    from .services import rows as scoped_rows
    contact = choose(ctx, data, "contactId", m.Contact, booking.contact_id if booking else None)
    if ctx.member.role == "staff" and not scoped_rows(ctx, m.Contact).filter(pk=contact.pk).exists():
        raise NotFound("Контакт не найден.")
    if lead and lead.contact_id and lead.contact_id != contact.pk:
        raise ValidationError({"contactId": "Контакт не совпадает с заявкой."})
    z = zone_for(ctx)
    if "startsAt" in data:
        start = aware_quarter(data["startsAt"], z)
    elif booking:
        start = booking.starts_at
    else:
        raise ValidationError({"startsAt": "Выберите свободный слот."})
    scheduling = not booking or (resource.pk, service.pk, start) != (booking.resource_id, booking.service_id, booking.starts_at)
    if booking:
        transition_rules(ctx, booking, action="move" if scheduling else "edit")
    if scheduling:
        if start <= timezone.now() or start > timezone.now() + timedelta(days=366):
            raise ValidationError({"startsAt": "Укажите будущий слот в пределах года."})
        permitted_service(ctx, resource, service)
        end = start + timedelta(minutes=service.duration_min)
        claim(ctx, resource, start, end, booking)
    else:
        end = booking.ends_at
    if not booking:
        booking = m.Appointment(company=ctx.company, status="held")
    values = {"resource": resource, "service": service, "contact": contact, "lead": lead,
              "starts_at": start, "ends_at": end}
    if "note" in data:
        values["note"] = data["note"]
    changes = s.changed_fields(booking, values)
    if pk and not changes:
        return booking
    for field, value in values.items():
        setattr(booking, field, value)
    try:
        with transaction.atomic():
            booking.save()
    except IntegrityError as exc:
        if getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None) != "no_overlapping_appointments":
            raise
        raise SlotUnavailable() from None
    trace_booking_edit(ctx, booking, prev, changes)
    return booking


@transaction.atomic
def set_status(ctx, pk, state, *, expected=None):
    ctx.company = lock_company(ctx)
    booking = booking_row(ctx, pk, lock=True)
    # Same lock order as store_booking. A stale decision must not trigger a save or trace.
    if expected is not None and s.changed_fields(booking, expected):
        raise BookingChanged()
    transition_rules(ctx, booking, action="cancel" if state == "cancelled" else state)
    if booking.status == "blocked" and state != "cancelled":
        raise ValidationError("Блокировку можно только снять.")
    if state == "booked" and booking.status != "held":
        raise ValidationError("Подтвердить можно только ожидающую запись.")
    if state in ("done", "no_show") and (booking.status != "booked" or booking.starts_at > timezone.now()):
        raise ValidationError("Нужна подтверждённая запись, время которой уже началось.")
    before = booking_snapshot(booking)
    booking.status = state
    booking.save(update_fields=["status"])
    trace(ctx, state, booking, before)
    return booking


class CalendarOptions(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request):
        ctx = activate(request)
        resources = resource_rows(ctx).order_by("name", "pk")[:200]
        branches = m.Branch.objects.filter(company=ctx.company, archived_at__isnull=True)
        if ctx.member.role == "staff":
            branches = branches.filter(pk__in=ctx.member.branch_ids)
        services = m.Service.objects.filter(company=ctx.company, active=True, duration_min__range=(1, 720))
        if ctx.member.role == "staff" and ctx.member.service_ids:
            services = services.filter(pk__in=ctx.member.service_ids)
        controls = policy(ctx)
        def list_pairs(rows):
            return [{"id": str(x.pk), "name": x.name} for x in rows.order_by("name", "pk")[:200]]
        return Response({
            "timezone": ctx.company.timezone,
            "resources": [{"id": str(x.pk), "name": x.name, "kind": x.kind,
                          "staffId": str(x.staff_id) if x.staff_id else None,
                          "branchId": str(x.branch_id) if x.branch_id else None}
                          for x in resources],
            "branches": list_pairs(branches),
            "staff": list_pairs(m.Staff.objects.filter(company=ctx.company, bookable=True)) if ctx.member.role == "owner" else [],
            "services": [{"id": str(x.pk), "name": x.name, "durationMin": x.duration_min} for x in services.order_by("name", "pk")[:200]],
            "policy": {"bufferBeforeMin": controls.buffer_before_min, "bufferAfterMin": controls.buffer_after_min,
                       "changeNoticeMin": controls.change_notice_min},
        })


def slots_for(ctx, data):
    day = data["date"]
    z = zone_for(ctx)
    if day < timezone.localdate(timezone=z) or day > timezone.localdate(timezone=z) + timedelta(days=366):
        raise ValidationError({"date": "Доступен период от сегодня до года."})
    resource = resource_for(ctx, data["resourceId"])
    service = s.obj(ctx, m.Service, data["serviceId"])
    if ctx.member.role == "staff" and ctx.member.service_ids and str(service.pk) not in ctx.member.service_ids:
        raise PermissionDenied("Услуга не назначена сотруднику.")
    permitted_service(ctx, resource, service)
    windows = get_window_context(ctx, resource, day)
    if not windows:
        return {"timezone": str(z), "configured": False, "slots": []}
    first = datetime.combine(day, time.min, z).astimezone(UTC)
    limit = datetime.combine(day + timedelta(days=1), time.min, z).astimezone(UTC)
    p = policy(ctx)
    before, after = timedelta(minutes=p.buffer_before_min), timedelta(minutes=p.buffer_after_min)
    conflicts = list(busy_rows(ctx, resource, first - before - after, limit + before + after)
                     .values_list("starts_at", "ends_at"))
    now = timezone.now()
    slots = []
    step, length = timedelta(minutes=STEP), timedelta(minutes=service.duration_min)
    current = first
    while current < limit:
        end = current + length
        if current > now and fits_windows(z, windows, current - before, end + after):
            busy = any(x < end + before + after and y > current - before - after for x, y in conflicts)
            slots.append({"startsAt": current.isoformat(), "endsAt": end.isoformat(), "available": not busy,
                          "reason": "occupied" if busy else ""})
        current += step
    return {"timezone": str(z), "configured": True, "slots": slots}


class CalendarSlots(APIView):
    @extend_schema(parameters=[SlotInput], responses=SlotsResult)
    def get(self, request):
        ctx = activate(request)
        data = checked(SlotInput, request.query_params.dict())
        return Response(slots_for(ctx, data))


class CalendarResources(APIView):
    @extend_schema(request=ResourceInput, responses={201: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self, request):
        ctx = activate(request)
        s.demand(ctx, "owner")
        lock_company(ctx)
        data = checked(ResourceInput, request.data)
        branch = get_object_or_404(m.Branch, company=ctx.company, pk=data["branchId"], archived_at=None) if data.get("branchId") else None
        specialist = get_object_or_404(m.Staff, company=ctx.company, pk=data["staffId"], bookable=True) if data.get("staffId") else None
        if specialist and specialist.branch_id and (not branch or specialist.branch_id != branch.pk):
            raise ValidationError({"staffId": "Выберите филиал этого специалиста."})
        resource = m.Resource.objects.create(company=ctx.company, name=data["name"], kind=data["kind"], branch=branch, staff=specialist)
        s.audit(ctx, "calendar.resource_created", resource.pk)
        return Response(serialize(resource), status=201)


class CalendarBookings(APIView):
    @extend_schema(operation_id="calendar_bookings_list", parameters=[BookingQuery], responses=OpenApiTypes.OBJECT)
    def get(self, request):
        ctx = activate(request)
        data = checked(BookingQuery, request.query_params.dict())
        start = data["date"]
        end = data.get("endDate", start)
        limit_day = timezone.localdate()
        if not 0 <= (end - start).days <= 91 or end > limit_day + timedelta(days=367) or start < limit_day - timedelta(days=3650):
            raise ValidationError({"date": "Интервал просмотра — до 92 дней."})
        z = zone_for(ctx)
        rows = s.rows(ctx, m.Appointment).filter(
            starts_at__lt=datetime.combine(end + timedelta(days=1), time.min, z),
            ends_at__gt=datetime.combine(start, time.min, z),
        )
        for key, field in (("resourceId", "resource_id"), ("serviceId", "service_id"), ("branchId", "resource__branch_id")):
            if key in data:
                rows = rows.filter(**{field: data[key]})
        return Response({"bookings": serialize(rows.order_by("starts_at", "pk")[:400], True)})

    @extend_schema(request=BookingInput, responses={201: OpenApiTypes.OBJECT, 409: OpenApiTypes.OBJECT})
    def post(self, request):
        ctx = activate(request)
        return Response(serialize(store_booking(ctx, checked(BookingInput, request.data))), status=201)


class CalendarBooking(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request, pk):
        ctx = activate(request)
        return Response(serialize(booking_row(ctx, pk)))

    @extend_schema(request=BookingInput, responses={200: OpenApiTypes.OBJECT, 409: OpenApiTypes.OBJECT})
    def patch(self, request, pk):
        ctx = activate(request)
        return Response(serialize(store_booking(ctx, checked(BookingInput, request.data), pk)))


class CalendarBookingStatus(APIView):
    @extend_schema(
        request=BookingState,
        description="Send the reviewed booking's seven expected fields in JSON. Timestamps must include "
                    "an offset. On 409 booking_changed, refresh and request a new decision. "
                    "Omitting expected performs the legacy status-only operation.",
        responses={200: OpenApiTypes.OBJECT, 400: {"$ref": "#/components/schemas/CoreApiError"},
                   409: {"$ref": "#/components/schemas/CoreApiError"}},
    )
    def post(self, request, pk):
        ctx = activate(request)
        data = checked(BookingState, request.data)
        return Response(serialize(set_status(ctx, pk, data["status"], expected=data.get("expected"))))


class CalendarHistory(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request, pk):
        ctx = activate(request)
        booking = booking_row(ctx, pk)
        history = m.Audit.objects.filter(company=ctx.company, entity=str(booking.pk),
                                         action__startswith="calendar.").order_by("-created_at")[:100]
        return Response({"history": [{"at": x.created_at, "action": x.action,
                                      "before": x.before, "after": x.after} for x in history]})


class CalendarExceptions(APIView):
    @extend_schema(parameters=[OpenApiParameter("date", OpenApiTypes.DATE)], responses=OpenApiTypes.OBJECT)
    def get(self, request):
        ctx = activate(request)
        s.demand(ctx, "owner")
        day = serializers.DateField().run_validation(request.query_params.get("date"))
        items = m.CalendarException.objects.filter(company=ctx.company, day=day)
        return Response({"exceptions": [serialize(x) for x in items[:200]]})

    @extend_schema(request=ExceptionInput, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def put(self, request):
        ctx = activate(request)
        s.demand(ctx, "owner")
        lock_company(ctx)
        data = checked(ExceptionInput, request.data)
        parents = ({"resource": resource_for(ctx, data["resourceId"])} if "resourceId" in data else {
            "branch": get_object_or_404(m.Branch, company=ctx.company, pk=data["branchId"], archived_at=None)
        })
        exception, _ = m.CalendarException.objects.update_or_create(
            company=ctx.company, day=data["date"], **parents,
            defaults={"windows": data["windows"], "label": data.get("label", "")},
        )
        s.audit(ctx, "calendar.exception_set", exception.pk)
        return Response(serialize(exception))


class CalendarExceptionDelete(APIView):
    @extend_schema(responses={204: None})
    @transaction.atomic
    def delete(self, request, pk):
        ctx = activate(request)
        s.demand(ctx, "owner")
        lock_company(ctx)
        row = get_object_or_404(m.CalendarException, company=ctx.company, pk=pk)
        s.audit(ctx, "calendar.exception_removed", row.pk)
        row.delete()
        return Response(status=204)


class CalendarSchedule(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request, target, pk):
        ctx = activate(request)
        s.demand(ctx, "owner")
        return Response({"hours": self.target(ctx, target, pk).hours})

    @staticmethod
    def target(ctx, target, pk):
        models = {"staff": m.Staff, "branches": m.Branch}
        if target not in models:
            raise NotFound()
        filters = {"archived_at__isnull": True} if target == "branches" else {}
        return get_object_or_404(models[target], company=ctx.company, pk=pk, **filters)

    @extend_schema(request=ScheduleInput, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def put(self, request, target, pk):
        ctx = activate(request)
        s.demand(ctx, "owner")
        lock_company(ctx)
        row = self.target(ctx, target, pk)
        before = row.hours
        row.hours = checked(ScheduleInput, request.data)["hours"]
        row.save(update_fields=["hours"])
        s.audit(ctx, "calendar.schedule_set", row.pk, before={"hours": before}, after={"hours": row.hours})
        return Response({"hours": row.hours})


class CalendarRules(APIView):
    @extend_schema(request=PolicyInput, responses=PolicyInput)
    @transaction.atomic
    def put(self, request):
        ctx = activate(request)
        s.demand(ctx, "owner")
        lock_company(ctx)
        data = checked(PolicyInput, request.data)
        row, _ = m.CalendarPolicy.objects.update_or_create(
            company=ctx.company, defaults={
                "buffer_before_min": data["bufferBeforeMin"], "buffer_after_min": data["bufferAfterMin"],
                "change_notice_min": data["changeNoticeMin"],
            },
        )
        s.audit(ctx, "calendar.rules_set", row.pk, after=data)
        return Response(data)
