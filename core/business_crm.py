"""Tenant/role-scoped contacts and leads, built on the existing CRM records."""
import csv
from io import StringIO
from pathlib import PurePath

from django.core import signing
from django.db import transaction
from django.db.models import Q, Case, When, Value, CharField, F
from django.http import HttpResponse
from django.utils import timezone
from django.utils.http import content_disposition_header
from drf_spectacular.utils import extend_schema, OpenApiParameter, OpenApiTypes
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from . import models as m
from . import services as service
from .api import context
from .business_crm_models import CRMContactNote, CRMContactProfile, CRMLeadFile, CRMLeadWorkflow, CRMStatusConfig
from .images import MAX_IMAGE_BYTES, normalize_image
from .organization import StrictSerializer, prepare
from .pagination import CorePagination, SEARCH_PARAMETER
from .serializers import phone

CHANNELS = ("phone", "telegram", "whatsapp", "instagram", "facebook", "widget", "email")
SOURCES = ("manual", "import", "referral", "web", "phone", "telegram", "whatsapp", "instagram", "facebook", "widget", "external")
STAGES = {"new": "Новая", "in_progress": "В работе", "awaiting_reply": "Ожидает ответа", "scheduled": "Запланирована",
          "completed": "Выполнена", "cancelled": "Отменена", "closed": "Закрыта"}
TO_LEGACY = dict(new="new", in_progress="in_progress", awaiting_reply="waiting", scheduled="in_progress",
                 completed="won", cancelled="lost", closed="won")
FROM_LEGACY = dict(new="new", in_progress="in_progress", waiting="awaiting_reply", won="closed", lost="cancelled")
LEAD_TYPES = ("booking", "consultation", "order", "complaint", "reschedule", "callback", "other")
RELATIONS = (("leads", m.Lead), ("calls", m.Call), ("conversations", m.Conversation), ("appointments", m.Appointment))
PAGING = [SEARCH_PARAMETER, OpenApiParameter("limit", int), OpenApiParameter("offset", int)]
COLUMNS = ("name", "phone", "email", "organization", "source", "tags")
MAX_CSV = 150_000
MAX_IMPORT = 250
MAX_EXPORT = 5_000


class Conflict(APIException):
    status_code = 409
    default_code = "conflict"
    default_detail = "Данные изменились. Обновите предварительный просмотр."


class CRMContactInput(StrictSerializer):
    name = serializers.CharField(max_length=100)
    phone = serializers.CharField(max_length=32, allow_null=True, allow_blank=True, required=False)
    email = serializers.EmailField(max_length=254, allow_blank=True, required=False)
    organization = serializers.CharField(max_length=160, allow_blank=True, required=False)
    source = serializers.ChoiceField(choices=SOURCES, required=False)
    channels = serializers.ListField(child=serializers.ChoiceField(choices=CHANNELS), max_length=7, required=False)
    tags = serializers.ListField(child=serializers.CharField(max_length=40), max_length=20, required=False)
    assigneeId = serializers.IntegerField(min_value=1, max_value=2**63-1, allow_null=True, required=False)

    def validate_phone(self, value):
        return phone(value) if value else None

    def validate_email(self, value):
        return value.lower()


class CRMLeadInput(StrictSerializer):
    title = serializers.CharField(max_length=200)
    type = serializers.ChoiceField(choices=LEAD_TYPES, default="other")
    contactId = serializers.UUIDField(allow_null=True, required=False)
    newContact = CRMContactInput(required=False, write_only=True)
    assigneeId = serializers.IntegerField(min_value=1, max_value=2**63-1, allow_null=True, required=False)
    priority = serializers.ChoiceField(choices=("normal", "urgent"), required=False)
    status = serializers.ChoiceField(choices=tuple(STAGES), required=False)
    tags = serializers.ListField(child=serializers.CharField(max_length=40), max_length=20, required=False)
    dueAt = serializers.DateTimeField(allow_null=True, required=False)


class CRMNoteInput(StrictSerializer):
    text = serializers.CharField(max_length=2_000)


class CRMFileInput(StrictSerializer):
    file = serializers.FileField()


class CRMMergeInput(StrictSerializer):
    primaryId = serializers.UUIDField()
    duplicateId = serializers.UUIDField()


class CRMConfirmInput(StrictSerializer):
    confirmation = serializers.CharField(max_length=512)


class CRMCSVInput(StrictSerializer):
    csv = serializers.CharField(max_length=MAX_CSV, trim_whitespace=False)
    confirmation = serializers.CharField(max_length=512, required=False)


class CRMStatusOutput(serializers.Serializer):
    labels = serializers.DictField(child=serializers.CharField(max_length=45))
    transitions = serializers.DictField(child=serializers.ListField(child=serializers.CharField(max_length=24)))


class CRMStatusInput(StrictSerializer):
    labels = serializers.DictField(child=serializers.CharField(max_length=45), required=False)
    transitions = serializers.DictField(
        child=serializers.ListField(child=serializers.CharField(max_length=24), max_length=7),
        required=False,
    )


def all_transitions():
    # A company that never customized its flow retains existing behaviour,
    # including staff closing a lead directly and legacy commands reopening it.
    return {src: [dst for dst in STAGES if dst != src] for src in STAGES}


def validate_transitions(graph):
    if not isinstance(graph, dict) or set(graph) != set(STAGES):
        raise ValidationError("Укажите переходы для всех семи статусов.")
    for src, targets in graph.items():
        if (not isinstance(targets, list) or not all(isinstance(t, str) and t in STAGES and t != src for t in targets)
                or len(set(targets)) != len(targets)):
            raise ValidationError("Переходы не могут повторяться или указывать на текущий либо неизвестный статус.")

    def reachable(start):
        seen, pending = set(), [start]
        while pending:
            node = pending.pop()
            if node not in seen:
                seen.add(node)
                pending.extend(graph[node])
        return seen

    if reachable("new") != set(STAGES):
        raise ValidationError("Каждый статус должен быть достижим от новой заявки.")
    terminal = {"completed", "cancelled", "closed"}
    for src in STAGES:
        if not (reachable(src) & terminal):
            raise ValidationError("Из каждого статуса должен существовать путь к завершению заявки.")
    return {src: [dst for dst in STAGES if dst in graph[src]] for src in STAGES}


def workflow_config(company):
    config = CRMStatusConfig.objects.filter(company=company).values_list("labels", flat=True).first() or {}
    if config.get("version") == 1:
        return {
            "labels": {**STAGES, **config["labels"]},
            "transitions": config["transitions"],
        }
    # Existing deployments stored the stage-to-label map directly.
    return {"labels": {**STAGES, **{k:v for k,v in config.items() if k in STAGES}}, "transitions": all_transitions()}


def enforce_lead_transition(c, current, target):
    if current == target:
        return
    cfg = workflow_config(c.company)
    if target not in cfg["transitions"].get(current, []):
        raise Conflict("Этот переход статуса не настроен для вашей компании.")


def enforce_legacy_lead_transition(c, lead, requested):
    # A workflow transition can be real even when the legacy code is unchanged.
    current = stage(c, lead)
    if isinstance(requested, str) and requested in FROM_LEGACY:
        target = FROM_LEGACY[requested]
        enforce_lead_transition(c, current, target)
        return current, target
    # Invalid legacy values continue through the existing field validation.
    return current, current


def ctx(request, owner=False):
    c = context(request)
    service.demand(c, "owner" if owner else "ops")
    return c


def contacts(c):
    active = m.Contact.objects.filter(company=c.company, crm_profile__archived_at__isnull=True)
    if c.member.role == "staff":
        # Match the legacy service's contact policy plus explicitly assigned contacts.
        active = active.filter(
            Q(created_by=c.user) | Q(crm_profile__assignee=c.user) | Q(lead__assignee=c.user)
            | Q(conversation__assignee=c.user) | Q(call__assignee=c.user)
        ).distinct()
    return active


def contact_for(c, pk, lock=False):
    visible = contacts(c).filter(pk=pk)
    if not visible.exists():
        raise NotFound()
    q = m.Contact.objects.filter(company=c.company, pk=pk, crm_profile__archived_at__isnull=True)
    # Avoid FOR UPDATE on the nullable side of the profile join.
    if lock:
        q = q.select_for_update(of=("self",))
    try:
        return q.get()
    except m.Contact.DoesNotExist as exc:
        raise NotFound() from exc


def leads(c):
    return service.rows(c, m.Lead).annotate(stage_code=Case(
        When(crm_workflow__legacy_status=F("status"), then=F("crm_workflow__stage")),
        *[When(status=old, then=Value(new)) for old, new in FROM_LEGACY.items()],
        default=Value("new"), output_field=CharField(),
    ))


def lead_for(c, pk, lock=False):
    row = leads(c).filter(pk=pk).first()
    if row is None:
        raise NotFound()
    if lock:
        return service.obj(c, m.Lead, pk, True)
    return row


def profile(c, row):
    return CRMContactProfile.objects.filter(company=c.company, contact=row).first()


def canonical_contact(company, row):
    # Used at trusted CRM ingestion points; no exposure across tenant scope.
    anchor = CRMContactProfile.objects.filter(company=company, contact=row, merged_into__isnull=False).values_list(
        "merged_into_id", flat=True,
    ).first()
    if anchor:
        return m.Contact.objects.filter(company=company, pk=anchor).first() or row
    return row


def contact_json(c, row):
    p = profile(c, row)
    return dict(id=str(row.pk), name=row.name, phone=row.phone, organization=row.organization,
                channels=row.channels, tags=row.tags, email=p.email if p else "", source=p.source if p else "",
                assigneeId=str(p.assignee_id) if p and p.assignee_id else None,
                archivedAt=p.archived_at if p else None,
                createdAt=row.created_at, lastSeenAt=row.last_seen_at)


def stage(c, row):
    if hasattr(row, "stage_code"):
        return row.stage_code
    p = CRMLeadWorkflow.objects.filter(company=c.company, lead=row, legacy_status=row.status).first()
    return p.stage if p else FROM_LEGACY.get(row.status, "new")


def lead_source(row):
    if row.source == "call":
        return "phone"
    if row.source == "chat":
        return row.channel if row.channel in CHANNELS else "widget"
    return row.channel if row.channel in ("external", "telegram", "whatsapp", "instagram", "facebook", "widget") else row.source


def lead_json(c, row):
    return dict(
        id=str(row.pk), number=row.number, title=row.title, status=stage(c, row),
        type=row.type, priority=row.priority, tags=row.tags,
        contactId=str(row.contact_id) if row.contact_id else None,
        assigneeId=str(row.assignee_id) if row.assignee_id else None,
        source=lead_source(row), dueAt=row.due_at, createdAt=row.created_at,
        updatedAt=row.updated_at, closedAt=row.closed_at,
    )


def can_write_contact(c, row):
    p = profile(c, row)
    return c.member.role != "staff" or row.created_by_id == c.user.pk or bool(p and p.assignee_id == c.user.pk)


def may_write_contact(c, row):
    if not can_write_contact(c, row):
        raise PermissionDenied("Контакт может редактировать его создатель или ответственный.")


def assignee(c, key):
    if c.member.role == "staff":
        if key != c.user.pk:
            raise PermissionDenied("Сотрудник может назначить только себя.")
        return key
    if key is not None and not m.Membership.objects.filter(company=c.company, user_id=key,
            disabled_at__isnull=True, role__in=("owner", "admin", "staff")).exists():
        raise NotFound("Ответственный не найден.")
    return key


def page(request, qs, project):
    pager = CorePagination()
    part = pager.paginate_queryset(qs, request)
    return pager.get_paginated_response([project(row) for row in part])


def term(request):
    value = request.query_params.get("search", "").strip()
    if len(value) > 100:
        raise ValidationError({"search": "Не более 100 символов."})
    return value


def filter_contacts(request, c):
    if request.query_params.get("archived") == "1":
        service.demand(c, "owner")
        q = m.Contact.objects.filter(company=c.company, crm_profile__archived_at__isnull=False, crm_profile__merged_into__isnull=True)
    else:
        q = contacts(c)
    needle = term(request)
    if needle:
        q = q.filter(Q(name__icontains=needle) | Q(phone__icontains=needle) | Q(organization__icontains=needle) | Q(crm_profile__email__icontains=needle))
    source = request.query_params.get("source")
    if source:
        q = q.filter(crm_profile__source=serializers.ChoiceField(choices=SOURCES).run_validation(source))
    tag = request.query_params.get("tag")
    if tag:
        tag = serializers.CharField(max_length=40).run_validation(tag)
        # JSON contains isn't portable to SQLite; use JSON key operators only
        # on PostgreSQL and preserve exact matching on test/development SQLite.
        from django.db import connection
        if connection.vendor == "postgresql":
            q = q.filter(tags__contains=[tag])
        else:
            q = q.filter(pk__in=[pk for pk, tags in q.values_list("pk", "tags") if tag in tags])
    assigned = request.query_params.get("assigneeId")
    if assigned:
        q = q.filter(crm_profile__assignee_id=serializers.IntegerField(min_value=1, max_value=2**63-1).run_validation(assigned))
    return q.order_by("-last_seen_at", "id")


def filter_leads(request, c):
    q = leads(c)
    needle = term(request)
    if needle:
        condition = Q(title__icontains=needle) | Q(contact__name__icontains=needle)
        if needle.isascii() and needle.isdecimal() and len(needle) <= 9:
            condition |= Q(number=int(needle))
        q = q.filter(condition)
    status = request.query_params.get("status")
    if status:
        q = q.filter(stage_code=serializers.ChoiceField(choices=tuple(STAGES)).run_validation(status))
    priority = request.query_params.get("priority")
    if priority:
        q = q.filter(priority=serializers.ChoiceField(choices=("normal", "urgent")).run_validation(priority))
    assigned = request.query_params.get("assigneeId")
    if assigned:
        q = q.filter(assignee_id=serializers.IntegerField(min_value=1, max_value=2**63-1).run_validation(assigned))
    return q.order_by("-created_at", "id")


def save_contact(c, data, row=None):
    values = {k: v for k, v in data.items() if k in ("name", "phone", "organization", "channels", "tags")}
    for k in ("channels", "tags"):
        if k in values:
            values[k] = list(dict.fromkeys(values[k]))
    next_phone = values.get("phone", row.phone if row else None)
    next_email = data.get("email", (profile(c, row).email if row and profile(c, row) else ""))
    if not (next_phone or next_email):
        raise ValidationError("Укажите телефон или email.")
    if next_phone:
        existing = m.Contact.objects.filter(company=c.company, phone=next_phone).exclude(pk=row.pk if row else None).first()
        if existing:
            if not contacts(c).filter(pk=existing.pk).exists() and c.member.role == "staff":
                raise NotFound("Контакт недоступен.")
            raise Conflict("Телефон уже относится к существующему контакту.")
    if row:
        for k, v in values.items():
            setattr(row, k, v)
        if values:
            row.save(update_fields=values)
    else:
        row = m.Contact.objects.create(company=c.company, created_by=c.user, **values)
    p, _ = CRMContactProfile.objects.get_or_create(company=c.company, contact=row)
    if "assigneeId" in data:
        p.assignee_id = assignee(c, data["assigneeId"])
    elif not p.assignee_id and c.member.role == "staff":
        p.assignee_id = c.user.pk
    if "email" in data:
        p.email = data["email"]
    if "source" in data:
        p.source = data["source"]
    p.save()
    return row


def note_json(row):
    return {"id": str(row.pk), "text": row.text, "at": row.created_at,
            "authorId": str(row.author_id) if row.author_id else None}


HISTORY_TYPES = {**dict(RELATIONS), "messages": m.Message}
HISTORY_TIME = {"calls": "started_at", "conversations": "last_message_at", "appointments": "starts_at"}


def history_rows(c, row, name):
    model = HISTORY_TYPES[name]
    by_contact = {"conversation__contact": row} if name == "messages" else {"contact": row}
    return service.rows(c, model).filter(**by_contact).order_by("-" + HISTORY_TIME.get(name, "created_at"), "-id")


def history_item(name, item):
    at = getattr(item, HISTORY_TIME.get(name, "created_at"))
    label = (item.title if name == "leads" else item.status if name == "appointments"
             else item.outcome if name == "calls" else item.body[:180] if name == "messages" else item.channel)
    result = {"kind": name, "id": str(item.pk), "at": at, "label": label}
    if name == "messages":
        result["conversationId"] = str(item.conversation_id)
    return result


def contact_history(c, row):
    # Compact initial overview. /history/ permits every scoped page by type.
    output = [history_item(name, item) for name in HISTORY_TYPES for item in history_rows(c, row, name)[:25]]
    return sorted(output, key=lambda item: (item["at"], item["id"]), reverse=True)[:100]


class ContactList(APIView):
    @extend_schema(operation_id="crm_contacts_list", parameters=[*PAGING, OpenApiParameter("source", str),
        OpenApiParameter("tag", str), OpenApiParameter("assigneeId", int), OpenApiParameter("archived", str)], responses=OpenApiTypes.OBJECT)
    def get(self, request):
        c = ctx(request)
        return page(c, filter_contacts(c, c), lambda x: contact_json(c, x))

    @extend_schema(request=CRMContactInput, responses={201: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self, request):
        c = ctx(request)
        row = save_contact(c, prepare(CRMContactInput, c.data))
        service.audit(c, "contact.create", row.pk, after={"module": "crm"})
        return Response(contact_json(c, row), status=201)


class ContactDetail(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request, pk):
        c = ctx(request)
        row = contact_for(c, pk)
        notes = CRMContactNote.objects.filter(company=c.company, contact=row).order_by("-created_at", "id")[:100]
        return Response({**contact_json(c, row), "canEdit": can_write_contact(c, row),
                         "history": contact_history(c, row), "notes": [note_json(x) for x in notes]})

    @extend_schema(request=CRMContactInput, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def patch(self, request, pk):
        c = ctx(request)
        row = contact_for(c, pk, lock=True)
        may_write_contact(c, row)
        data = prepare(CRMContactInput, c.data, partial=True)
        row = save_contact(c, data, row)
        service.audit(c, "contact.update", row.pk, after={"fields": sorted(data)})
        return Response(contact_json(c, row))

    @extend_schema(responses={204: None})
    @transaction.atomic
    def delete(self, request, pk):
        c = ctx(request, owner=True)
        row = contact_for(c, pk, lock=True)
        p, _ = CRMContactProfile.objects.get_or_create(company=c.company, contact=row)
        p.archived_at = timezone.now()
        p.save(update_fields=["archived_at"])
        service.audit(c, "contact.archive", row.pk)
        return Response(status=204)


class ContactHistory(APIView):
    @extend_schema(parameters=[OpenApiParameter("kind", str, required=True), OpenApiParameter("limit", int),
        OpenApiParameter("offset", int)], responses=OpenApiTypes.OBJECT)
    def get(self, request, pk):
        c = ctx(request)
        row = contact_for(c, pk)
        kind = serializers.ChoiceField(choices=tuple(HISTORY_TYPES)).run_validation(c.query_params.get("kind"))
        return page(c, history_rows(c, row, kind), lambda event: history_item(kind, event))


class ContactRestore(APIView):
    @extend_schema(request=None, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request, pk):
        c = ctx(request, owner=True)
        record = CRMContactProfile.objects.select_for_update(of=("self",)).filter(
            company=c.company, contact_id=pk, contact__company=c.company, archived_at__isnull=False, merged_into__isnull=True,
        ).first()
        if record is None:
            raise NotFound()
        record.archived_at = None
        record.save(update_fields=["archived_at"])
        service.audit(c, "contact.restore", pk)
        return Response(contact_json(c, record.contact))


class ContactNoteView(APIView):
    @extend_schema(request=CRMNoteInput, responses={201: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self, request, pk):
        c = ctx(request)
        row = contact_for(c, pk, lock=True)
        may_write_contact(c, row)
        value = prepare(CRMNoteInput, c.data)["text"]
        note = CRMContactNote.objects.create(company=c.company, contact=row, author=c.user, text=value)
        service.audit(c, "contact.comment", row.pk, after={"noteId": str(note.pk)})
        return Response(note_json(note), status=201)


class ContactDuplicates(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request):
        c = ctx(request, owner=True)
        needle = term(c)
        if not needle:
            raise ValidationError("Укажите имя, телефон или email для поиска возможных дублей.")
        return page(c, filter_contacts(c, c).filter(crm_profile__archived_at__isnull=True), lambda x: contact_json(c, x))


def merge_snapshot(c, primary, duplicate):
    p, d = profile(c, primary), profile(c, duplicate)
    counts = {name: model.objects.filter(company=c.company, contact=duplicate).count() for name, model in RELATIONS}
    counts["notes"] = CRMContactNote.objects.filter(company=c.company, contact=duplicate).count()
    return {
        "fields": [primary.name, primary.phone, primary.notes, primary.organization, primary.channels, primary.tags,
                   p.email if p else "", duplicate.name, duplicate.phone, duplicate.notes, duplicate.organization,
                   duplicate.channels, duplicate.tags, d.email if d else ""],
        "counts": counts,
    }


def merge_sig(c, primary, duplicate):
    from django.utils.crypto import salted_hmac
    import json
    state = merge_snapshot(c, primary, duplicate)
    return salted_hmac("crm-contact-merge", json.dumps(state, sort_keys=True, ensure_ascii=False), algorithm="sha256").hexdigest()


def merge_pair(c, primary, duplicate):
    """Hold both rows and preserve the absorbed row and alternate identifiers."""
    if primary.pk == duplicate.pk:
        raise ValidationError("Укажите два разных контакта.")
    for _, model in RELATIONS:
        model.objects.filter(company=c.company, contact=duplicate).update(contact=primary)
    CRMContactNote.objects.filter(company=c.company, contact=duplicate).update(contact=primary)
    p, _ = CRMContactProfile.objects.get_or_create(company=c.company, contact=primary)
    d, _ = CRMContactProfile.objects.get_or_create(company=c.company, contact=duplicate)
    primary.channels = list(dict.fromkeys(primary.channels + duplicate.channels))
    primary.tags = list(dict.fromkeys(primary.tags + duplicate.tags))
    primary.interactions_count = min(2**31-1, primary.interactions_count + duplicate.interactions_count)
    primary.last_seen_at = max(primary.last_seen_at, duplicate.last_seen_at)
    primary.organization = primary.organization or duplicate.organization
    primary.notes = "\n\n".join(dict.fromkeys(x for x in (primary.notes, duplicate.notes) if x))
    if not primary.phone and duplicate.phone:
        primary.phone, duplicate.phone = duplicate.phone, None
        duplicate.save(update_fields=["phone"])
    primary.save()
    if not p.email and d.email:
        p.email = d.email
        p.save(update_fields=["email"])
    # Flatten existing absorbed aliases, preserving their PII and uniqueness.
    CRMContactProfile.objects.filter(company=c.company, merged_into=duplicate).update(merged_into=primary)
    d.archived_at, d.merged_into = timezone.now(), primary
    d.save(update_fields=["archived_at", "merged_into"])
    service.audit(c, "contact.merge", primary.pk, after={"absorbedId": str(duplicate.pk)})
    return primary


def lock_pair(c, a, b):
    if a == b:
        raise ValidationError("Укажите два разных контакта.")
    rows = {row.pk: row for row in m.Contact.objects.filter(company=c.company, pk__in=[a, b],
        crm_profile__archived_at__isnull=True).order_by("pk").select_for_update(of=("self",))}
    if len(rows) != 2:
        raise NotFound()
    return rows[a], rows[b]


def signed(data, salt):
    return signing.dumps(data, salt=salt)


def from_signed(c, token, salt):
    try:
        data = signing.loads(token, salt=salt, max_age=600)
    except signing.BadSignature as exc:
        raise Conflict("Предварительный просмотр устарел.") from exc
    if data[:2] != [str(c.company.pk), str(c.user.pk)]:
        raise NotFound()
    return data[2:]


class ContactMergePreview(APIView):
    @extend_schema(request=CRMMergeInput, responses=OpenApiTypes.OBJECT)
    def post(self, request):
        c = ctx(request, owner=True)
        data = prepare(CRMMergeInput, c.data)
        primary = contact_for(c, data["primaryId"])
        duplicate = contact_for(c, data["duplicateId"])
        if primary.pk == duplicate.pk:
            raise ValidationError("Укажите два разных контакта.")
        state = merge_snapshot(c, primary, duplicate)
        token = signed([str(c.company.pk), str(c.user.pk), str(primary.pk), str(duplicate.pk),
                        merge_sig(c, primary, duplicate)], "crm-merge")
        return Response({"primary": contact_json(c, primary), "duplicate": contact_json(c, duplicate),
                         "moves": state["counts"], "confirmation": token})


class ContactMerge(APIView):
    @extend_schema(request=CRMConfirmInput, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request):
        import uuid
        c = ctx(request, owner=True)
        a, b, expected = from_signed(c, prepare(CRMConfirmInput, c.data)["confirmation"], "crm-merge")
        primary, duplicate = lock_pair(c, uuid.UUID(a), uuid.UUID(b))
        if expected != merge_sig(c, primary, duplicate):
            raise Conflict()
        return Response(contact_json(c, merge_pair(c, primary, duplicate)))


def csv_rows(c, content):
    text = content.lstrip("\ufeff")
    try:
        reader = csv.DictReader(StringIO(text, newline=""), strict=True)
        if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames) or set(reader.fieldnames) - set(COLUMNS) or "name" not in reader.fieldnames:
            raise ValidationError("Заголовок CSV должен содержать name и допускает phone,email,organization,source,tags.")
        results, errors, phones = [], [], set()
        for number, raw in enumerate(reader, 2):
            if number > MAX_IMPORT + 1:
                raise ValidationError(f"Не более {MAX_IMPORT} записей.")
            try:
                if None in raw or any(value is None for value in raw.values()) or any("\x00" in value for value in raw.values()):
                    raise ValidationError("Проверьте количество и содержимое колонок.")
                clean = {k: raw[k] for k in ("name", "phone", "email", "organization") if k in raw}
                if clean.get("phone", "").startswith("'+"):
                    clean["phone"] = clean["phone"][1:]
                clean["source"] = raw.get("source") or "import"
                clean["tags"] = [v.strip() for v in raw.get("tags", "").split("|") if v.strip()]
                clean = prepare(CRMContactInput, clean)
                number_value = clean.get("phone")
                if not (number_value or clean.get("email")):
                    raise ValidationError("Укажите телефон или email.")
                if number_value and (number_value in phones or m.Contact.objects.filter(company=c.company, phone=number_value).exists()):
                    raise ValidationError("Телефон повторяется или уже зарегистрирован.")
                if number_value:
                    phones.add(number_value)
                results.append(clean)
            except ValidationError as exc:
                errors.append({"row": number, "message": "Проверьте поля строки или дублирующийся телефон."})
        if not (results or errors):
            raise ValidationError("CSV не содержит контактов.")
        return results, errors
    except csv.Error as exc:
        raise ValidationError("Некорректный формат CSV.") from exc


def csv_fingerprint(content):
    from django.utils.crypto import salted_hmac
    return salted_hmac("crm-contact-import", content, algorithm="sha256").hexdigest()


class ContactImportPreview(APIView):
    @extend_schema(request=CRMCSVInput, responses=OpenApiTypes.OBJECT)
    def post(self, request):
        c = ctx(request)
        service.demand(c, "edit_ops")
        data = prepare(CRMCSVInput, c.data)
        rows, errors = csv_rows(c, data["csv"])
        token = signed([str(c.company.pk), str(c.user.pk), csv_fingerprint(data["csv"])], "crm-import") if not errors else None
        return Response({"valid": len(rows), "errors": errors, "confirmation": token})


class ContactImport(APIView):
    @extend_schema(request=CRMCSVInput, responses={201: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self, request):
        c = ctx(request)
        service.demand(c, "edit_ops")
        data = prepare(CRMCSVInput, c.data)
        if not data.get("confirmation"):
            raise ValidationError("Подтвердите предварительный просмотр.")
        if from_signed(c, data["confirmation"], "crm-import") != [csv_fingerprint(data["csv"])]:
            raise Conflict()
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        fingerprint = csv_fingerprint(data["csv"])
        if m.Audit.objects.filter(company=c.company, action="contact.import", after__fingerprint=fingerprint).exists():
            raise Conflict("Этот набор строк уже импортирован.")
        rows, errors = csv_rows(c, data["csv"])
        if errors:
            raise Conflict("После предварительного просмотра появились ошибки или дубликаты.")
        for row in rows:
            save_contact(c, row)
        service.audit(c, "contact.import", c.company.pk, after={"count": len(rows), "fingerprint": fingerprint})
        return Response({"imported": len(rows)}, status=201)


def csv_attachment(columns, items):
    buf = StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(columns)
    for item in items:
        copied = []
        for value in item:
            value = "" if value is None else str(value)
            if value.lstrip().startswith(("=", "+", "-", "@")) or value[:1] in ("\t", "\r", "\n"):
                value = "'" + value
            copied.append(value)
        writer.writerow(copied)
    return {"csv": buf.getvalue()}


class ContactExport(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request):
        c = ctx(request, owner=True)
        q = filter_contacts(c, c)
        if q.count() > MAX_EXPORT:
            raise ValidationError("Сузьте фильтр для экспорта до 5000 контактов.")
        rows = (contact_json(c, x) for x in q.iterator())
        result = csv_attachment(COLUMNS, ([row[k] if k != "tags" else "|".join(row[k]) for k in COLUMNS] for row in rows))
        service.audit(c, "contact.export", c.company.pk)
        return Response(result, headers={"Cache-Control": "private, no-store"})


def apply_lead(c, row, data):
    old_stage = stage(c, row)
    next_stage = data.get("status", old_stage)
    enforce_lead_transition(c, old_stage, next_stage)
    before = service.lead_snapshot(row, old_stage)
    values = {}
    if "contactId" in data:
        values["contact"] = contact_for(c, data["contactId"]) if data["contactId"] else None
    if "assigneeId" in data:
        values["assignee_id"] = assignee(c, data["assigneeId"])
    for key in ("title", "type", "priority", "tags"):
        if key in data:
            values[key] = list(dict.fromkeys(data[key])) if key == "tags" else data[key]
    if "dueAt" in data:
        values["due_at"] = data["dueAt"]
    changes = service.changed_fields(row, values)
    if old_stage != next_stage:
        # Distinct stages can share one legacy code (e.g. scheduled/in_progress).
        changes.add("status")
        row.status = TO_LEGACY[next_stage]
        if next_stage in ("completed", "cancelled", "closed"):
            row.closed_at = row.closed_at or timezone.now()
        else:
            row.closed_at = None
        CRMLeadWorkflow.objects.update_or_create(company=c.company, lead=row,
            defaults={"stage": next_stage, "legacy_status": row.status})
    if not changes:
        return row
    for field, value in values.items():
        setattr(row, field, value)
    row.save()
    after = {**service.lead_snapshot(row, next_stage), "fields": sorted(changes)}
    m.LeadEvent.objects.create(company=c.company, lead=row, actor=c.user,
        action="status" if next_stage != old_stage else "field", before=before, after=after)
    service.audit(c, "lead.crm_update", row.pk, before=before, after=after)
    return row


class LeadList(APIView):
    @extend_schema(operation_id="crm_leads_list", parameters=[*PAGING, OpenApiParameter("status", str),
        OpenApiParameter("priority", str), OpenApiParameter("assigneeId", int)], responses=OpenApiTypes.OBJECT)
    def get(self, request):
        c = ctx(request)
        return page(c, filter_leads(c, c), lambda x: lead_json(c, x))

    @extend_schema(request=CRMLeadInput, responses={201: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self, request):
        c = ctx(request)
        data = prepare(CRMLeadInput, c.data)
        if data.get("contactId") and data.get("newContact"):
            raise ValidationError("Выберите контакт или внесите новый, но не оба сразу.")
        if data.get("contactId"):
            contact_for(c, data["contactId"])
        if data.get("newContact"):
            contact = save_contact(c, data.pop("newContact"))
            service.audit(c, "contact.create", contact.pk, after={"module": "crm_lead"})
            data["contactId"] = contact.pk
        if "assigneeId" in data:
            assignee(c, data["assigneeId"])
        row = service.new_lead(c, {"title": data["title"], "type": data["type"],
            "priority": data.get("priority", "normal")}, staff_manual=True)
        row = apply_lead(c, row, data)
        return Response(lead_json(c, row), status=201)


def event_json(row):
    # Legacy snapshots can carry PII. Only stable workflow metadata crosses this boundary.
    def safe(payload):
        return {k: payload[k] for k in ("status", "assigneeId", "fields", "fileId")
                if isinstance(payload, dict) and k in payload}
    return dict(id=str(row.pk), action=row.action, at=row.created_at,
        actorId=str(row.actor_id) if row.actor_id else None, comment=row.comment,
        before=safe(row.before), after=safe(row.after))


def file_json(row):
    return dict(id=str(row.pk), name=row.name, mediaType=row.media_type, at=row.created_at)


class LeadDetail(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request, pk):
        c = ctx(request)
        row = lead_for(c, pk)
        events = m.LeadEvent.objects.filter(company=c.company, lead=row).order_by("-created_at", "id")[:100]
        files = CRMLeadFile.objects.filter(company=c.company, lead=row).defer("content").order_by("-created_at", "id")
        contact = contact_json(c, contact_for(c, row.contact_id)) if row.contact_id and contacts(c).filter(pk=row.contact_id).exists() else None
        return Response({**lead_json(c, row), "contact": contact, "history": [event_json(x) for x in events],
                         "files": [file_json(x) for x in files]})

    @extend_schema(request=CRMLeadInput, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def patch(self, request, pk):
        c = ctx(request)
        row = lead_for(c, pk, lock=True)
        data = prepare(CRMLeadInput, c.data, partial=True)
        if "newContact" in data:
            raise ValidationError("Новый контакт можно добавить при создании заявки или из раздела «Контакты».")
        if c.member.role == "staff" and set(data) - {"status", "assigneeId"}:
            raise PermissionDenied("Сотрудник меняет статус и отвечает только за свои заявки.")
        return Response(lead_json(c, apply_lead(c, row, data)))


class LeadNoteView(APIView):
    @extend_schema(request=CRMNoteInput, responses={201: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self, request, pk):
        c = ctx(request)
        row = lead_for(c, pk, lock=True)
        note = prepare(CRMNoteInput, c.data)["text"]
        event = m.LeadEvent.objects.create(company=c.company, lead=row, action="comment", actor=c.user, comment=note)
        service.audit(c, "lead.comment", row.pk, after={"eventId": str(event.pk)})
        return Response(event_json(event), status=201)


class LeadFiles(APIView):
    parser_classes = [MultiPartParser]

    @extend_schema(request=CRMFileInput, responses={201: OpenApiTypes.OBJECT})
    @transaction.atomic
    def post(self, request, pk):
        c = ctx(request)
        row = lead_for(c, pk, lock=True)
        upload = prepare(CRMFileInput, c.data)["file"]
        if not 0 < upload.size <= MAX_IMAGE_BYTES:
            raise ValidationError("Файл должен быть не более 1 МБ.")
        if CRMLeadFile.objects.filter(company=c.company, lead=row).count() >= 5:
            raise ValidationError("В заявке может быть до пяти файлов.")
        if upload.content_type in ("image/png", "image/jpeg"):
            content, mime, ext = normalize_image(upload), "image/png", ".png"
        elif upload.content_type == "text/plain":
            try:
                value = upload.read(MAX_IMAGE_BYTES+1).decode("utf-8")
                if len(value.encode("utf-8")) > MAX_IMAGE_BYTES or "\x00" in value:
                    raise ValueError()
            except (UnicodeError, ValueError) as exc:
                raise ValidationError("Ожидается обычный UTF-8 текст.") from exc
            content, mime, ext = value.encode("utf-8"), "text/plain", ".txt"
        else:
            raise ValidationError("Допустимы только PNG, JPEG или UTF-8 TXT.")
        stem = PurePath(upload.name).stem.replace("\\", "").strip().strip(".")
        name = "".join(ch for ch in stem if ch.isalnum() or ch in " ._-")[:140] or "attachment"
        file = CRMLeadFile.objects.create(company=c.company, lead=row, author=c.user, name=name+ext, media_type=mime, content=content)
        after = {"fileId": str(file.pk)}
        m.LeadEvent.objects.create(company=c.company, lead=row, action="file", actor=c.user, after=after)
        service.audit(c, "lead.file", row.pk, after=after)
        return Response(file_json(file), status=201)


class LeadFileDownload(APIView):
    @extend_schema(responses={(200, "application/octet-stream"): OpenApiTypes.BINARY})
    def get(self, request, pk, file_id):
        c = ctx(request)
        lead = lead_for(c, pk)
        file = CRMLeadFile.objects.filter(company=c.company, lead=lead, pk=file_id).first()
        if file is None:
            raise NotFound()
        return HttpResponse(bytes(file.content), content_type="application/octet-stream", headers={
            "Content-Disposition": content_disposition_header(True, file.name),
            "Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        })


class LeadExport(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request):
        c = ctx(request, owner=True)
        q = filter_leads(c, c)
        if q.count() > MAX_EXPORT:
            raise ValidationError("Сузьте фильтр до 5000 заявок.")
        fields = ("number", "title", "status", "priority", "source", "assigneeId", "dueAt")
        rows = (lead_json(c, x) for x in q.iterator())
        service.audit(c, "lead.export", c.company.pk)
        return Response(csv_attachment(fields, ([r[f] for f in fields] for r in rows)),
                        headers={"Cache-Control": "private, no-store"})


class Statuses(APIView):
    @extend_schema(responses=CRMStatusOutput)
    def get(self, request):
        c = ctx(request)
        return Response(workflow_config(c.company))

    @extend_schema(request=CRMStatusInput, responses=CRMStatusOutput)
    @transaction.atomic
    def patch(self, request):
        c = ctx(request, owner=True)
        data = prepare(CRMStatusInput, c.data)
        if not data:
            raise ValidationError("Укажите названия или разрешённые переходы.")
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        before = workflow_config(c.company)
        proposed = data.get("labels", {})
        labels = {**before["labels"], **proposed}
        if set(proposed)-set(STAGES):
            raise ValidationError("В ядре используются семь фиксированных кодов статусов.")
        if len({v.casefold() for v in labels.values()}) != len(STAGES):
            raise ValidationError("Названия статусов должны различаться.")
        transitions = validate_transitions(data["transitions"]) if "transitions" in data else before["transitions"]
        after = {"labels": labels, "transitions": transitions}
        CRMStatusConfig.objects.update_or_create(company=c.company, defaults={"labels": {"version": 1, **after}})
        if after != before:
            service.audit(c, "lead.status_config", c.company.pk, before=before, after=after)
        return Response(after)


class AssigneeOptions(APIView):
    @extend_schema(responses=OpenApiTypes.OBJECT)
    def get(self, request):
        c = ctx(request)
        q = m.Membership.objects.filter(company=c.company, disabled_at__isnull=True,
            role__in=("owner", "admin", "staff")).select_related("user").order_by("created_at", "id")
        if c.member.role == "staff":
            q = q.filter(user=c.user)
        return Response({"items": [{"id": str(x.user_id), "name": x.display_name or x.user.get_full_name() or "Сотрудник"}
                                  for x in q[:250]]})
