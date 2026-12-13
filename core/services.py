import json, math, uuid
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from django.db import transaction
from django.db.models import Sum, Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError, PermissionDenied, NotFound
from rest_framework import serializers
from . import models as m
from .serializers import camel, serialize, serializer_for, phone

# Packaged Russian JSON is UTF-8 independently of the operating system locale.
BLOCKS = json.loads((Path(__file__).parent / "questionnaire.json").read_text(encoding="utf-8"))
DEFAULT_ASSISTANT = dict(
    voice="ru-female-1",
    speed=1,
    name="Ассистент",
    greeting="Здравствуйте! Я AI-ассистент. Звонок записывается. Чем помочь?",
    farewell="Спасибо за обращение!",
    mode="leads",
    pronunciation=[],
    handoffRules="",
    salesScript="",
    handoffQueue=[],
    handoffTimeoutS=20,
    noAnswerPhrase="Передам вашу просьбу администратору.",
    maxCallMinutes=10,
    onLimit="leads_only",
)
DEFAULT_PLAN = dict(
    key="start",
    name="Не назначен",
    priceMinor=0,
    currency="KGS",
    minutes=0,
    aiDialogs=0,
    lines=0,
    modes=["leads", "consult"],
)


LANGUAGE_CODES = {"ru", "ky", "kk", "en", "uz", "tg", "tr", "zh"}


def normalize_languages(value):
    """Read both historical comma-separated values and new JSON arrays."""
    import re

    parts = value if isinstance(value, list) else [value] if isinstance(value, str) else []
    result = []
    for part in parts:
        if not isinstance(part, str):
            continue
        for item in re.split(r"[,;\n]+", part):
            code = item.strip()
            if code.lower() in LANGUAGE_CODES:
                code = code.lower()
            if code and code not in result:
                result.append(code)
    return result


@dataclass(frozen=True)
class ServiceContext:
    """Trusted system actor (e.g. AI assistant). It has no user or membership and
    never inherits the rights of a human who started the process (AI 06)."""

    company: object
    actor_name: str = "service:ai-assistant"
    user: object = None
    member: object = None
    META: dict = field(default_factory=dict)


def is_service(ctx):
    return isinstance(ctx, ServiceContext)


def audit(ctx, action, entity, before=None, after=None):
    if is_service(ctx):
        actor = ctx.actor_name
    elif action.startswith(("lead.", "calendar.")):
        # Stable staff reference, not a copied name or sign-in address.
        actor = f"user:{ctx.user.pk}"
    else:
        actor = ctx.user.get_full_name() or ctx.user.email
    item = m.Audit.objects.create(
        company=ctx.company,
        actor_name=actor,
        action=action,
        entity=str(entity),
        before=before,
        after=after,
        ip=ctx.META.get("REMOTE_ADDR"),
    )
    if action.startswith("kb.") and action not in ("kb.publish", "kb.rollback"):
        from core.gateway6.events import domain_emit
        from uuid import UUID
        try:
            target = UUID(str(entity))
        except ValueError:
            target = ctx.company.pk
        domain_emit(ctx.company.pk, "knowledge.updated", target, key=item.pk, occurred_at=item.created_at)
    if action == "assistant.update":
        from core.gateway6.events import domain_emit
        domain_emit(ctx.company.pk, "assistant.config_updated", entity, key=item.pk, occurred_at=item.created_at)
    return item


def demand(ctx, action):
    role = ctx.member.role
    allowed = {
        "ops": ["owner", "admin", "staff"],
        "edit_ops": ["owner", "admin"],
        "kb": ["owner"],
        "publish": ["owner"],
        "ai": ["owner", "admin"],
        "team": ["owner"],
        "billing": ["owner", "accountant"],
        "owner": ["owner"],
    }
    if (
        action == "kb"
        and role == "admin"
        and ctx.member.permissions.get("edit_questionnaire")
    ):
        return
    if role not in allowed[action]:
        raise PermissionDenied("Недостаточно прав.")


def rows(ctx, model):
    qs = model.objects.filter(company=ctx.company)
    if model in [
        m.Lead,
        m.Call,
        m.Conversation,
        m.Contact,
        m.Appointment,
        m.Resource,
        m.Ticket,
        m.Waitlist,
        m.Message,
    ]:
        demand(ctx, "ops")
    if model is m.Contact:
        from .business_crm_models import CRMContactProfile

        qs = qs.exclude(pk__in=CRMContactProfile.objects.filter(
            company=ctx.company, archived_at__isnull=False,
        ).values("contact_id"))
    if ctx.member.role == "staff":
        if model in [m.Lead, m.Call, m.Conversation]:
            qs = qs.filter(assignee=ctx.user)
        if model is m.Appointment:
            qs = qs.filter(lead__assignee=ctx.user)
        if model is m.Contact:
            qs = qs.filter(
                Q(created_by=ctx.user)
                | Q(pk__in=CRMContactProfile.objects.filter(
                    company=ctx.company, assignee=ctx.user,
                ).values("contact_id"))
                | Q(lead__assignee=ctx.user)
                | Q(conversation__assignee=ctx.user)
                | Q(call__assignee=ctx.user)
            ).distinct()
        if model is m.Message:
            qs = qs.filter(conversation__assignee=ctx.user)
    return qs


def obj(ctx, model, id, lock=False):
    qs = rows(ctx, model)
    if lock:
        qs = qs.select_for_update()
    try:
        uuid.UUID(str(id))
        return qs.get(pk=id)
    except (model.DoesNotExist, ValueError):
        raise NotFound("Объект не найден.")


def changed_fields(instance, values):
    """Compare typed values in memory; persist only server-known field names."""
    fields = set()
    for key, value in values.items():
        column = instance._meta.get_field(key).attname
        if getattr(instance, column) != getattr(value, "pk", value):
            fields.add(camel(column))
    return fields


def save(ctx, model, data, instance=None, readonly=(), *, changes=None, **save_kwargs):
    s = serializer_for(model, readonly)(
        instance,
        data=data,
        partial=instance is not None,
        context={"company": ctx.company},
    )
    s.is_valid(raise_exception=True)
    if changes is not None and instance is not None:
        changes.update(changed_fields(instance, s.validated_data))
        if not changes:
            return instance
    return s.save(company=ctx.company, **save_kwargs)


def draft(company, *, read_only=False):
    with transaction.atomic():
        current = m.Questionnaire.objects.filter(company=company, status="draft").first()
        if current:
            return current
        if not read_only:
            m.Company.objects.select_for_update().get(pk=company.pk)
            current = m.Questionnaire.objects.filter(company=company, status="draft").first()
            if current:
                return current
        last = m.Questionnaire.objects.filter(company=company).order_by("-version").first()
        # Dashboard reads need the same defaults without creating a draft or taking a write lock.
        values = dict(company=company, status="draft", version=last.version + 1 if last else 1,
                      fields=last.fields.copy() if last else {})
        return m.Questionnaire(**values) if read_only else m.Questionnaire.objects.create(**values)


def kb_state(ctx, *, read_only=False):
    from . import business_knowledge as kb

    q = draft(ctx.company, read_only=read_only)
    tables = {
        key: serialize(model.objects.filter(company=ctx.company), True)
        for key, model in [
            ("services", m.Service),
            ("staff", m.Staff),
            ("faq", m.Faq),
            ("branches", m.Branch),
        ]
    }
    count = {
        k: len([x for x in tables[k] if x.get("active", True)])
        for k in ["services", "staff", "faq"]
    }
    score = 0
    available = 0
    weights = {"required": 2, "recommended": 1, "optional": 0.5}
    mode = (m.Assistant.objects.filter(company=ctx.company).values_list("settings",flat=True).first() or {}).get("mode","leads")
    sphere = q.fields.get("company.sphere") or ctx.company.sphere
    not_applicable = q.fields.get(kb.NA_KEY,{})
    progress_by_block = {}
    for b in BLOCKS:
        if b.get("table"):
            progress = min(1,count[b["table"]] / {"services":5,"staff":2,"faq":10}[b["table"]])
        else:
            applicable = [f for f in kb.scope_fields(b,q.fields,sphere) if kb.applicable(f,q.fields,mode) and (f["key"] not in not_applicable or kb.is_required(f,q.fields,mode))]
            total = sum(weights[f["level"]] for f in applicable)
            if not total:
                continue
            progress = sum(weights[f["level"]] for f in applicable if kb.filled(q.fields.get(f["key"]))) / total
        score += b["weight"] * progress
        available += b["weight"]
        progress_by_block[b["id"]] = round(100 * progress)
    q.completeness = math.floor(score * 100 / available + 0.5) if available else 0
    versions = list(
        m.Questionnaire.objects.filter(company=ctx.company).order_by("-version")
    )
    published = next((v for v in versions if v.status == "published"), None)
    meta = lambda v: dict(
        version=v.version,
        status=v.status,
        publishedAt=v.published_at.isoformat() if v.published_at else None,
        completeness=v.completeness,
        author=(v.snapshot or {}).get("publication", {}).get("author"),
    )
    old = published.fields if published else {}
    state = dict(
        draft=meta(q),
        published=meta(published) if published else None,
        versions=[meta(v) for v in versions],
        fields=q.fields,
        sphere=sphere, mode=mode, staffTransfer=q.fields.get(kb.STAFF_TRANSFER,{}), notApplicable=not_applicable, blockProgress=progress_by_block,
        fieldSources={k: "manual" for k in q.fields},
        changedSincePublish=[
            k for k in set(q.fields) | set(old) if q.fields.get(k) != old.get(k)
        ],
        unanswered=serialize(
            m.Unanswered.objects.filter(company=ctx.company, resolved=False), True
        ),
        **tables,
    )

    state["missingRequired"] = required_missing(state,mode)
    state["contradictions"] = kb.contradictions(state)
    return state


def required_missing(state, mode="leads"):
    from . import business_knowledge as kb

    missing = []
    values=state["fields"]
    for b in BLOCKS:
        for f in kb.scope_fields(b,values,state.get("sphere","other")):
            if kb.is_required(f,values,mode) and not kb.filled(values.get(f["key"])):
                missing.append(f["key"])
    if kb.filled(values.get("promo.text")) and not kb.promo_period(values.get("promo.dates")) and "promo.dates" not in missing:
        missing.append("promo.dates")
    services = [row for row in state.get("services",[]) if row.get("active",True) and row.get("name","").strip()]
    if not services:
        missing.append("services")
    if mode in {"booking","semi"} and any(not row.get("durationMin") for row in services):
        missing.append("services.duration")
    if len({row["question"].strip().casefold() for row in state.get("faq",[]) if row.get("active",True) and row.get("question","").strip() and row.get("shortAnswer","").strip()})<10:
        missing.append("faq")
    return missing


@transaction.atomic
def publish(ctx, rollback=None):
    from . import business_knowledge as kb
    from copy import deepcopy

    demand(ctx, "publish")
    m.Company.objects.select_for_update().get(pk=ctx.company.pk)
    state = kb_state(ctx)
    q = draft(ctx.company)
    q.completeness = state["draft"]["completeness"]
    if rollback is not None:
        old = (
            m.Questionnaire.objects.filter(company=ctx.company, version=rollback)
            .exclude(status="draft")
            .first()
        )
        if not old:
            raise NotFound("Версия не найдена.")
        q.fields = {**old.fields, **{key:value for key,value in q.fields.items() if key in {kb.PROMOTION_WINDOWS,kb.STAFF_TRANSFER}}}
        q.snapshot = deepcopy(old.snapshot)
        q.completeness = old.completeness
        # Restore the published content, not operational data. Resurrecting
        # a branch, employee or service would bypass its own lifecycle.
    else:
        missing = required_missing(state, assistant(ctx)["mode"])
        if missing:
            raise ValidationError(
                {
                    "fields": missing,
                    "detail": "Заполните обязательные поля перед публикацией.",
                }
            )
        q.fields = {**q.fields, "style.languages": normalize_languages(q.fields.get("style.languages"))}
        q.snapshot = {
            k: state[k] for k in ["fields", "services", "staff", "faq", "branches"]
        }
        q.snapshot["fields"] = q.fields.copy()
        q.snapshot["services"] = [x for x in state["services"] if x["active"]]
        q.snapshot["faq"] = [x for x in state["faq"] if x["active"]]
        q.snapshot["knowledge"] = kb.knowledge_snapshot(ctx)
        q.snapshot["staffTransfer"] = kb.staff_snapshot(ctx,q.fields)
        from .gateway6.ops_info import publication_facts

        q.snapshot["gatewayFacts"] = publication_facts(ctx.company)
    q.snapshot["publication"] = {"author":ctx.user.get_full_name() or ctx.user.email,"restoredFrom":rollback}
    m.Questionnaire.objects.filter(company=ctx.company, status="published").update(
        status="archived"
    )
    q.status = "published"
    q.published_at = timezone.now()
    q.save()
    m.Questionnaire.objects.create(
        company=ctx.company,
        version=q.version + 1,
        fields=q.fields,
        completeness=q.completeness,
    )
    audit(ctx, "kb.rollback" if rollback else "kb.publish", q.version)
    from core.gateway6.events import domain_emit
    domain_emit(ctx.company.pk, "knowledge.published", q.pk, key=q.pk, occurred_at=q.published_at)
    return q.version


def assistant(ctx):
    a, _ = m.Assistant.objects.get_or_create(company=ctx.company)
    return {**DEFAULT_ASSISTANT, **a.settings}


def lead_snapshot(row, stage=None):
    """Operational workflow values only. Free text and customer attributes stay in CRM."""
    return {
        "status": stage or row.status, "type": row.type, "priority": row.priority,
        "assigneeId": str(row.assignee_id or ""),
        "dueAt": row.due_at.isoformat() if row.due_at else None,
        "closedAt": row.closed_at.isoformat() if row.closed_at else None,
    }


@transaction.atomic
def new_lead(ctx, data, source="manual", source_id=None, *, staff_manual=False, staff_chat=False):
    if not is_service(ctx):
        # The scoped Inbox command verifies and locks staff's conversation
        # before intentionally permitting creation under this trusted flag.
        demand(ctx, "ops" if staff_manual and source == "manual" or staff_chat and source == "chat" else "edit_ops")
    company = m.Company.objects.select_for_update().get(pk=ctx.company.pk)
    contact = None
    if data.get("phone"):
        contact, _ = m.Contact.objects.get_or_create(
            company=company,
            phone=phone(data["phone"]),
            defaults={
                "name": data.get("name", ""),
                "channels": ["phone" if source != "chat" else "widget"],
            },
        )
        from .business_crm import canonical_contact

        contact = canonical_contact(company, contact)
    clean = {
        k: v
        for k, v in data.items()
        if k in ["title", "type", "priority", "payload", "channel"]
    }
    clean.update(
        number=company.next_lead_number,
        source=source,
        sourceId=source_id,
        contactId=str(contact.id) if contact else data.get("contactId"),
        assigneeId=str(ctx.user.pk) if ctx.user else None,
        dueAt=(
            timezone.now()
            + timedelta(minutes=15 if data.get("priority") == "urgent" else 120)
        ).isoformat(),
    )
    lead = save(ctx, m.Lead, clean)
    company.next_lead_number += 1
    company.save(update_fields=["next_lead_number"])
    m.LeadEvent.objects.create(
        company=company,
        lead=lead,
        actor=ctx.user,
        actor_kind="service" if is_service(ctx) else "user",
        action="created",
    )
    # The tenant-scoped post_save signal already queues lead.new and,
    # if assigned, staff.assigned. Do not create a second notice containing
    # the raw title outside the recipient preferences and delivery history.
    # Durable queue; no fake external delivery without a configured provider.
    m.Outbox.objects.create(
        company=company,
        kind="lead_created",
        payload={"leadId": str(lead.id)},
        idempotency_key=f"lead:{lead.id}",
    )
    audit(ctx, "lead.create", lead.id, after=lead_snapshot(lead))
    return lead


@transaction.atomic
def update_lead(ctx, id, patch):
    demand(ctx, "ops")
    lead = obj(ctx, m.Lead, id, True)
    if not isinstance(patch, dict):
        raise ValidationError("Ожидается объект изменений.")
    if ctx.member.role == "staff":
        if not isinstance(patch, dict) or "status" not in patch or set(patch) - {"status", "lostReason"} or ("lostReason" in patch and patch["status"] != "lost"):
            raise PermissionDenied("Менеджер может менять только статус своей заявки.")
        if patch["status"] == "lost" and not patch.get("lostReason"):
            raise ValidationError({"lostReason": "Укажите причину отказа."})
    before = lead_snapshot(lead)
    changes = set()
    if "status" in patch:
        from .business_crm import enforce_legacy_lead_transition

        current_stage, next_stage = enforce_legacy_lead_transition(ctx, lead, patch["status"])
        if current_stage != next_stage:
            changes.add("status")
            before["workflowStage"] = current_stage
    patch = patch.copy()
    if patch.get("status") in ["won", "lost"] and (patch["status"] != lead.status or not lead.closed_at):
        patch["closedAt"] = timezone.now().isoformat()
    lead = save(
        ctx,
        m.Lead,
        patch,
        lead,
        readonly=["number", "source", "source_id", "contact", "created_at"],
        changes=changes,
    )
    if not changes:
        return lead
    after = {**lead_snapshot(lead), "fields": sorted(changes)}
    if "status" in changes:
        from .business_crm_models import CRMLeadWorkflow

        if "workflowStage" in before:
            after["workflowStage"] = next_stage
        CRMLeadWorkflow.objects.filter(company=ctx.company, lead=lead).delete()
    m.LeadEvent.objects.create(
        company=ctx.company,
        lead=lead,
        actor=ctx.user,
        action="status" if "status" in changes else "field",
        before=before,
        after=after,
    )
    audit(ctx, "lead.update", lead.id, before, after)
    return lead


@transaction.atomic
def book(ctx, data, id=None):
    from .business_calendar import (aware_quarter, booking_snapshot, claim, lock_company,
                                    permitted_service, resource_for, trace_booking_edit, transition_rules, SlotUnavailable)
    demand(ctx, "edit_ops")
    ctx.company = lock_company(ctx)
    a = obj(ctx, m.Appointment, id, True) if id else None
    if not isinstance(data, dict):
        raise ValidationError("Ожидается объект записи.")
    allowed = {"resourceId", "serviceId", "startsAt", "durationMin", "contactName", "contactPhone", "note", "block"}
    if set(data) - allowed:
        raise ValidationError("Неизвестные поля записи.")
    resource_id = data.get("resourceId", str(a.resource_id) if a else None)
    resource = resource_for(ctx, resource_id)
    obj(ctx, m.Resource, resource_id, True)
    from .business_calendar import zone_for
    start_value = data.get("startsAt", a.starts_at.isoformat() if a else "")
    start = aware_quarter(start_value, zone_for(ctx))
    if start <= timezone.now():
        raise ValidationError("Укажите будущую дату и время.")
    duration = data.get(
        "durationMin", int((a.ends_at - a.starts_at).total_seconds() / 60) if a else 60
    )
    if not isinstance(duration, int) or not 15 <= duration <= 720 or duration % 15:
        raise ValidationError("Длительность от 15 до 720 минут с шагом 15 минут.")
    if a:
        transition_rules(ctx, a, action="move")
        if a.status == "blocked":
            raise ValidationError("Эту блокировку нельзя перенести.")
    prior = booking_snapshot(a)
    changes = set()
    contact = a.contact if a else None
    blocked = data.get("block", False) if not a else a.status == "blocked"
    if not isinstance(blocked, bool):
        raise ValidationError("Некорректный тип записи.")
    if not blocked:
        service_id = data.get("serviceId", str(a.service_id) if a and a.service_id else None)
        service = obj(ctx, m.Service, service_id)
        if not service.active:
            raise ValidationError({"serviceId": "Услуга недоступна."})
        # Configured services always determine their duration, including old callers.
        if service.duration_min:
            permitted_service(ctx, resource, service)
            duration = service.duration_min
        name = serializers.CharField(min_length=2, max_length=100).run_validation(
            data.get("contactName", a.contact.name if a and a.contact else None)
        ).strip()
        p = phone(data.get("contactPhone", a.contact.phone if a and a.contact else ""))
        contact, _ = m.Contact.objects.get_or_create(
            company=ctx.company,
            phone=p,
            defaults={"name": name, "channels": ["phone"]},
        )
        if contact.name != name:
            contact.name = name
            contact.save(update_fields=["name"])
            changes.add("contactName")
    end = start + timedelta(minutes=duration)
    try:
        claim(ctx, resource, start, end, a, strict=False)
    except SlotUnavailable:
        # Preserve the older command's validation status; typed v1 calendar uses 409.
        raise ValidationError("Время занято. Выберите другой слот.") from None
    clean = dict(
        resourceId=str(resource.id),
        startsAt=start.isoformat(),
        endsAt=end.isoformat(),
        contactId=str(contact.id) if contact else None,
        status="blocked" if blocked else (a.status if a else "held"),
        note=data.get("note", a.note if a else ""),
    )
    if not blocked:
        clean["serviceId"] = str(service.id)
    a = save(ctx, m.Appointment, clean, a, changes=changes)
    trace_booking_edit(ctx, a, prior, changes)
    return a



def usage(ctx):
    sub = (
        m.Subscription.objects.filter(
            company=ctx.company, period_end__gt=timezone.now()
        )
        .order_by("-period_start")
        .first()
    )
    if not sub:
        return dict(
            minutesUsed=0,
            minutesTotal=0,
            dialogsUsed=0,
            dialogsTotal=0,
            linesBusy=0,
            linesTotal=0,
            periodStart=timezone.now().isoformat(),
            periodEnd=timezone.now().isoformat(),
            overagePolicy="stop_ai",
            forecast=0,
        )
    secs = (
        m.Call.objects.filter(
            company=ctx.company,
            started_at__gte=sub.period_start,
            started_at__lt=sub.period_end,
        ).aggregate(n=Sum("billed_seconds"))["n"]
        or 0
    )
    # Bill a channel/contact only once in each rolling 24h dialogue window.
    groups = {}
    dialogs = 0
    for c in m.Conversation.objects.filter(
        company=ctx.company,
        created_at__gte=sub.period_start,
        created_at__lt=sub.period_end,
    ).order_by("created_at"):
        key = (c.channel, c.contact_id or c.external_id or str(c.pk))
        if key not in groups or c.created_at - groups[key] >= timedelta(hours=24):
            dialogs += 1
            groups[key] = c.created_at
    return dict(
        minutesUsed=secs / 60,
        minutesTotal=sub.minutes_total,
        dialogsUsed=dialogs,
        dialogsTotal=sub.dialogs_total,
        linesBusy=m.Call.objects.filter(company=ctx.company, ended_at=None).count(),
        linesTotal=sub.lines_total,
        periodStart=sub.period_start.isoformat(),
        periodEnd=sub.period_end.isoformat(),
        overagePolicy=sub.overage_policy,
        overageCapMinor=sub.overage_cap_minor,
        forecast=0,
    )
