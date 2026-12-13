import hashlib, json, re, uuid
from datetime import timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from django.contrib.auth import get_user_model
from django.db import transaction, IntegrityError
from django.db.models import Q, Max
from django.utils import timezone
from rest_framework import serializers, viewsets
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView
from drf_spectacular.utils import extend_schema, inline_serializer, OpenApiTypes
from . import models as m
from .auth import digest
from .identity_views import LoginView, lock_account, revoke_all, revoke_family
from .erasure import remove_delivery_state
from .middleware import set_tenant
from .pagination import SEARCH_PARAMETER, search_rows
from .isolation import runtime_database_issues, tenant_cache_key
from .serializers import CALL_INTERNAL, camel, serialize, serializer_for, phone
from . import services as s


def context(request):
    wanted = request.headers.get("X-Company-ID")
    memberships = m.Membership.objects.filter(
        user=request.user, disabled_at=None, removed_at=None
    ).order_by("created_at")
    if wanted:
        try:
            memberships = memberships.filter(company_id=uuid.UUID(wanted))
        except ValueError:
            raise NotFound()
    for member in memberships:
        set_tenant(member.company_id)
        company = m.Company.objects.filter(pk=member.company_id, archived_at__isnull=True).exclude(status__in=("closed", "suspended")).first()
        if company:
            request.member = member
            request.company = company
            if request.method not in ("GET","HEAD","OPTIONS"):
                from .platform5.plans_guard import check_request_entitlement
                check_request_entitlement(company.pk,request)
            return request
    raise NotFound("Компания не найдена.")


@extend_schema(responses=OpenApiTypes.OBJECT)
class SessionView(APIView):
    def get(self, request):
        try:
            c = context(request)
        except NotFound:
            if request.headers.get("X-Company-ID"):
                raise
            c = None
        return Response(dict(userId=str(request.user.pk), companyId=str(c.company.pk) if c else None,
                             email=request.user.email, member=serialize(c.member) if c else None))

    @transaction.atomic
    def delete(self, request):
        user = lock_account(request.user)
        revoke_family(user, request.auth)
        return Response(status=204)


@extend_schema(responses=OpenApiTypes.OBJECT)
class SessionsView(APIView):
    def get(self, request):
        return Response(
            [
                {
                    "id": str(x.pk),
                    "createdAt": x.created_at,
                    "expiresAt": x.expires_at,
                    "current": x.pk == request.auth.pk,
                    "refreshExpiresAt": x.refresh_expires_at,
                }
                for x in m.AccessSession.objects.filter(
                    user=request.user, revoked_at=None
                ).filter(Q(expires_at__gt=timezone.now()) | Q(refresh_expires_at__gt=timezone.now())).order_by("-created_at")
            ]
        )

    @transaction.atomic
    def delete(self, request):
        revoke_all(lock_account(request.user))
        return Response(status=204)


READ_MODELS = {
    "getCompany": m.Company,
    "getMembers": m.Membership,
    "getBranches": m.Branch,
    "getNumbers": m.PhoneNumber,
    "listCalls": m.Call,
    "listLeads": m.Lead,
    "listContacts": m.Contact,
    "getInvoices": m.Invoice,
    "getIntegrations": m.Integration,
    "getAudit": m.Audit,
    "listConversations": m.Conversation,
    "getNotificationPrefs": m.Preference,
}


def timeline(c, contact):
    items = []
    for lead in s.rows(c, m.Lead).filter(contact=contact):
        items.append(
            dict(
                kind="lead",
                id=str(lead.pk),
                at=lead.created_at.isoformat(),
                title=f"#{lead.number} {lead.title}",
                subtitle=lead.status,
                href=f"/app/leads?open={lead.pk}",
            )
        )
    for call in s.rows(c, m.Call).filter(contact=contact):
        items.append(
            dict(
                kind="call",
                id=str(call.pk),
                at=call.started_at.isoformat(),
                title=call.summary or "Звонок",
                subtitle=call.outcome,
                href=f"/app/calls?open={call.pk}",
            )
        )
    return sorted(items, key=lambda x: x["at"], reverse=True)[:50]


def analytics(c, days):
    s.demand(c, "ops")
    tz = ZoneInfo(c.company.timezone)
    now = timezone.now()
    since = now - timedelta(days=days)
    calls = list(s.rows(c, m.Call).filter(started_at__gte=since))
    leads = list(s.rows(c, m.Lead).filter(created_at__gte=since))
    heat = [[0] * 24 for _ in range(7)]
    for x in calls:
        dt = x.started_at.astimezone(tz)
        heat[dt.weekday()][dt.hour] += 1
    daykey = lambda d: d.astimezone(tz).date().isoformat()
    byday = []
    for i in reversed(range(days)):
        day = daykey(now - timedelta(days=i))
        byday.append(
            dict(
                day=day,
                calls=sum(daykey(x.started_at) == day for x in calls),
                leads=sum(daykey(x.created_at) == day for x in leads),
            )
        )
    transfers = [x for x in calls if x.transferred]
    return dict(
        funnel=[
            {"key": k, "value": v}
            for k, v in [
                ("calls", len(calls)),
                (
                    "target",
                    sum(x.type not in ["spam", "irrelevant", ""] for x in calls),
                ),
                ("leads", len(leads)),
                ("won", sum(x.status == "won" for x in leads)),
            ]
        ],
        heat=heat,
        byDay=byday,
        transfers=dict(
            total=len(transfers),
            share=len(transfers) / len(calls) if calls else 0,
            answered=None,  # Historical data do not record confirmed human pickup on transfer.
            reasons={},
        ),
    )


def demand_number_manager(c):
    if c.member.role == "owner" or (
        c.member.role == "admin" and c.member.permissions.get("integrations") is True
    ):
        return
    raise PermissionDenied("Недостаточно прав для управления номерами.")


def number_payload(value, creating=False):
    allowed = {"e164", "operator", "branchId", "receive", "noAnswerSeconds"}
    if not isinstance(value, dict) or set(value) - allowed or (creating and not value.get("e164")):
        raise ValidationError("Допустимы только номер, филиал и режим приёма звонков.")
    return value


def public_number(c, number):
    item = serialize(number)
    verified = bool(number.trunk_id and m.Call.objects.filter(
        company=c.company, number=number, trunk_id=number.trunk_id,
        state__in=["received", "active", "completed"],
    ).exists())
    item.pop("trunkId", None)
    # The template, operator confirmation and destination are provisioned by
    # telephony staff. Company members cannot assert any of them via commands.
    template = number.forwarding_template
    safe_template = bool(re.fullmatch(r"[0-9*#+ ]*\{destination\}[0-9*#+ ]*", template))
    safe_destination = bool(re.fullmatch(r"\+[1-9][0-9]{7,14}", number.forwarding_destination))
    confirmed = bool(number.trunk_id and number.operator and
                     number.operator == number.forwarding_operator and safe_template and safe_destination)
    item.pop("forwardingTemplate", None)
    item.pop("forwardingOperator", None)
    item["forwardingCommand"] = template.replace("{destination}", number.forwarding_destination) if confirmed else None
    item.update(trunkConfigured=bool(number.trunk_id),
                connectionStatus="verified" if verified else "pending" if number.trunk_id else "added")
    return item


def read(c, name, id=None, days=30):
    if name == "getNumbers":
        if c.member.role not in ["owner", "admin"]:
            raise PermissionDenied("Недостаточно прав.")
        return [public_number(c, n) for n in s.rows(c, m.PhoneNumber).order_by("created_at")]
    if name == "getIntegrations":
        if c.member.role not in ["owner", "admin"]:
            raise PermissionDenied()
        keys = [
            ("telegram_notify", "channels", "1a"),
            ("telegram_channel", "channels", "1b"),
            ("widget", "channels", "1b"),
            ("whatsapp", "channels", "2"),
            ("instagram", "channels", "2"),
            ("bitrix24", "crm", "2"),
            ("amocrm", "crm", "2"),
            ("google_calendar", "calendars", "2"),
            ("yclients", "calendars", "3"),
            ("google_sheets", "sheets", "2"),
            ("webhooks", "developers", "2"),
            ("api", "developers", "3"),
        ]
        # There are no provider credentials, OAuth flows or connection checks for
        # these catalogue entries yet. A stored Integration.status is not proof
        # that a provider is connected (including old demo rows).
        return [
            dict(
                key=key,
                group=group,
                phase=phase,
                status="not_implemented",
                errors24h=0,
            )
            for key, group, phase in keys
        ]
    if name in READ_MODELS:
        model = READ_MODELS[name]
        if model is m.Company:
            return serialize(c.company)
        if model is m.Membership:
            rows = model.objects.filter(company=c.company, disabled_at__isnull=True).select_related("user").order_by("created_at")
            if c.member.role in ("staff", "accountant"):
                rows = rows.filter(user=c.user)
            if c.member.role == "admin":
                return [dict(id=str(row.pk), userId=str(row.user_id), name=row.user.get_full_name() or row.user.email,
                             role=row.role, permissions={}, branchIds=[], disabledAt=None) for row in rows]
            return serialize(rows, True)
        if model is m.Branch:
            rows = model.objects.filter(company=c.company, archived_at__isnull=True).order_by("created_at")
            if c.member.role in ("staff", "accountant"):
                rows = rows.filter(pk__in=c.member.branch_ids if c.member.role == "staff" else [])
            return serialize(rows, True)
        if model is m.Invoice:
            s.demand(c, "billing")
        if model is m.Audit:
            s.demand(c, "owner")
        if model is m.Preference:
            return {
                str(c.user.pk): serialize(
                    model.objects.filter(company=c.company, user=c.user), True
                )
            }
        return serialize(s.rows(c, model).order_by("-created_at"), True)
    if name == "getQuestionnaire":
        if c.member.role not in ["owner", "admin"]:
            raise PermissionDenied()
        return s.kb_state(c)
    if name == "getAssistant":
        if c.member.role not in ["owner", "admin"]:
            raise PermissionDenied()
        return s.assistant(c)
    if name in ("getCurrentPlan", "getOperationalPlan"):
        s.demand(c, "billing" if name == "getCurrentPlan" else "edit_ops")
        from .platform5.plans_guard import current, is_active
        assignment = current(c.company.pk)
        if assignment:
            limits=assignment.version.limits
            modes=limits.get("assistantModes",[]) if is_active(assignment) else []
            if name=="getOperationalPlan":
                return {"modes":modes}
            return {"key":assignment.version.plan.code,"name":assignment.version.label,
                    "priceMinor":None,"currency":assignment.version.currency or c.company.currency,
                    "minutes":limits.get("minutes") or 0,"aiDialogs":limits.get("dialogs") or 0,
                    "lines":limits.get("lines") or 0,"modes":modes}
        sub = m.Subscription.objects.filter(company=c.company).order_by("-period_start").first()
        plan = sub.plan if sub and sub.plan else s.DEFAULT_PLAN
        if name == "getOperationalPlan":
            modes = plan.get("modes", []) if isinstance(plan, dict) else []
            return {"modes": [mode for mode in modes if isinstance(mode, str)] if isinstance(modes, list) else []}
        return plan
    if name == "getUsage":
        s.demand(c, "billing")
        from .platform5.plans_guard import current, quotas
        assignment=current(c.company.pk)
        if assignment:
            usage=quotas(c.company.pk,assignment)
            return {"minutesUsed":usage["minutes"]["used"],"minutesTotal":usage["minutes"]["limit"] or 0,
                    "dialogsUsed":usage["dialogs"]["used"],"dialogsTotal":usage["dialogs"]["limit"] or 0,
                    "linesBusy":usage["lines"]["used"],"linesTotal":usage["lines"]["limit"] or 0,
                    "periodStart":assignment.starts_at,"periodEnd":assignment.ends_at,
                    "overagePolicy":"stop_ai","forecast":None}
        return s.usage(c)
    if name == "getPlans":
        # Prices are assigned by platform staff; do not invent commercial terms.
        return [read(c, "getCurrentPlan")]
    if name == "getNotifications":
        return serialize(
            m.Notification.objects.filter(company=c.company)
            .filter(Q(user=c.user) | Q(user=None))
            .order_by("-created_at")[:100],
            True,
        )
    if name == "getApiKeys":
        return []  # Public developer API is phase 3.
    if name == "getIntegrationLogs":
        if c.member.role not in ["owner", "admin"]:
            raise PermissionDenied()
        return []
    if name == "getSidebarStats":
        q = s.kb_state(c, read_only=True) if c.member.role in ["owner", "admin"] else None
        return dict(
            newUnassignedLeads=m.Lead.objects.filter(
                company=c.company, status="new", assignee=None
            ).count()
            if c.member.role in ["owner", "admin"]
            else 0,
            unansweredCount=len(q["unanswered"]) if q else 0,
            kbLow=bool(q and q["draft"]["completeness"] < 50),
        )
    if name == "getCalendar":
        s.demand(c, "ops")
        calendar = {
            key: serialize(
                (s.rows(c, model).exclude(status="cancelled") if model is m.Appointment else s.rows(c, model)).order_by("created_at"), True
            )
            for key, model in [
                ("resources", m.Resource),
                ("appointments", m.Appointment),
                ("services", m.Service),
                ("branches", m.Branch),
            ]
        }
        calendar.update(tickets=[], waitlist=[])  # Clinic records have a dedicated registrar-only API.
        calendar["services"] = [service for service in calendar["services"] if service["active"]]
        return calendar
    if name == "getCall":
        call = s.obj(c, m.Call, id)
        return serialize(call)
    if name == "getLead":
        lead = s.obj(c, m.Lead, id)
        return dict(
            lead=serialize(lead),
            events=serialize(lead.events.all().order_by("created_at"), True),
            call=serialize(s.obj(c, m.Call, lead.source_id))
            if lead.source == "call" and lead.source_id
            else None,
            history=timeline(c, lead.contact) if lead.contact else [],
            dialog=serialize(
                s.rows(c, m.Message)
                .filter(conversation_id=lead.source_id)
                .order_by("created_at"),
                True,
            )
            if lead.source == "chat"
            else [],
        )
    if name == "getContact":
        contact = s.obj(c, m.Contact, id)
        return dict(
            contact=serialize(contact),
            timeline=timeline(c, contact),
            leads=serialize(s.rows(c, m.Lead).filter(contact=contact), True),
        )
    if name == "getConversation":
        conv = s.obj(c, m.Conversation, id)
        return dict(
            conversation=serialize(conv),
            messages=serialize(conv.messages.order_by("created_at"), True),
            contact=serialize(conv.contact) if conv.contact else None,
            timeline=timeline(c, conv.contact) if conv.contact else [],
            leads=serialize(s.rows(c, m.Lead).filter(contact=conv.contact), True)
            if conv.contact
            else [],
            otherChats=serialize(
                s.rows(c, m.Conversation)
                .filter(contact=conv.contact)
                .exclude(pk=conv.pk),
                True,
            )
            if conv.contact
            else [],
            quickReplies=[],
            templates=[],
        )
    if name == "getAnalytics":
        return analytics(c, days)
    if name == "getOverview":
        from .business_onboarding import owner_overview

        s.demand(c, "edit_ops")
        tz = ZoneInfo(c.company.timezone)
        today = timezone.now().astimezone(tz).date()
        yesterday = today - timedelta(days=1)
        calls = list(s.rows(c, m.Call))
        leads = list(s.rows(c, m.Lead))
        q = s.kb_state(c, read_only=True) if c.member.role != "staff" else None
        tc = [x for x in calls if x.started_at.astimezone(tz).date() == today]
        yc = [x for x in calls if x.started_at.astimezone(tz).date() == yesterday]
        hours = lambda xs: [
            sum(x.started_at.astimezone(tz).hour == h for x in xs) for h in range(24)
        ]
        missed = [x for x in tc if x.outcome == "missed"]
        if c.member.role == "owner":
            u = s.usage(c)
        else:
            # Do not calculate or reveal billed minutes for operational admin.
            # Active lines are operational, not pricing or charged consumption.
            lines = m.Subscription.objects.filter(company=c.company, period_end__gt=timezone.now()).order_by(
                "-period_start"
            ).values_list("lines_total", flat=True).first()
            u = {"minutesUsed": 0, "minutesTotal": 0, "linesBusy": sum(x.ended_at is None for x in calls),
                 "linesTotal": lines or 0}
        bystatus = {
            key: sum(x.status == key for x in leads)
            for key in ["new", "in_progress", "waiting", "won", "lost"]
        }
        attention = []
        for lead in leads:
            if lead.status in ["won", "lost"]:
                continue
            kind = (
                "complaint"
                if lead.type == "complaint"
                else "urgent"
                if lead.priority == "urgent"
                else "sla"
                if lead.due_at and lead.due_at < timezone.now() and not lead.assignee_id
                else None
            )
            if kind:
                attention.append(
                    dict(
                        id=str(lead.pk),
                        kind=kind,
                        title=lead.title,
                        subtitle=lead.contact.name if lead.contact else "",
                        at=lead.created_at.isoformat(),
                        href=f"/app/leads?open={lead.pk}",
                        leadId=str(lead.pk),
                    )
                )
        for call in calls:
            if call.outcome == "missed" and not call.callback_done_at:
                attention.append(
                    dict(
                        id=str(call.pk),
                        kind="missed",
                        title=call.caller,
                        subtitle="",
                        at=call.started_at.isoformat(),
                        href=f"/app/calls?open={call.pk}",
                        callId=str(call.pk),
                        phone=call.caller,
                    )
                )
        attention.sort(
            key=lambda x: (
                {"complaint": 0, "urgent": 1, "sla": 2, "missed": 3}[x["kind"]],
                x["at"],
            )
        )
        return dict(
            kpi=dict(
                callsToday=len(tc),
                callsYesterday=len(yc),
                callsSpark=hours(tc)[8:22],
                answeredPct=round(100 * (len(tc) - len(missed)) / len(tc))
                if tc
                else 100,
                newLeads=sum(
                    x.status == "new" and x.assignee_id is None for x in leads
                ),
                missed=len(missed),
                missedReason="",
                minutesLeft=max(0, u["minutesTotal"] - u["minutesUsed"]),
                minutesForecast=0,
                minutesTotal=u["minutesTotal"],
                kbIndex=q["draft"]["completeness"] if q else 0,
                unanswered=len(q["unanswered"]) if q else 0,
            ),
            attention=attention[:15],
            hours=dict(today=hours(tc), yesterday=hours(yc)),
            status=dict(
                aiMode=c.company.ai_mode,
                linesBusy=u["linesBusy"],
                linesTotal=u["linesTotal"],
                numbers=[{"id": str(n.pk), "e164": n.e164} for n in s.rows(c, m.PhoneNumber)],
                integrations=read(c, "getIntegrations"),
                lastPublish=q["published"] if q else None,
            ),
            firstWeek=len(calls) < 10,
            leadStats=dict(
                total=len(leads),
                today=sum(x.created_at.astimezone(tz).date() == today for x in leads),
                newUnassigned=sum(
                    x.status == "new" and not x.assignee_id for x in leads
                ),
                processed=bystatus["won"] + bystatus["lost"],
                byStatus=bystatus,
            ),
            recent=[],
            **owner_overview(c),
        )
    raise NotFound("Неизвестный запрос.")


@extend_schema(responses=OpenApiTypes.OBJECT)
class ReadView(APIView):
    def get(self, request, name):
        c = context(request)
        try:
            days = max(1, min(90, int(request.query_params.get("days", 30))))
        except ValueError:
            raise ValidationError("Некорректный период.")
        response = Response(read(c, name, request.query_params.get("id"), days))
        if name == "getOverview":
            response["Cache-Control"] = "private, no-store"
        return response


class CommandInput(serializers.Serializer):
    args = serializers.ListField(
        child=serializers.JSONField(allow_null=True), max_length=10
    )


    def validate_args(self, args):
        name = self.context.get("name")
        object_at = 0 if name in {
            "createLead", "createContact", "updateAssistant",
            "updateCompany", "inviteMember", "createAppointment", "addToWaitlist",
            "simulateClientMessage",
        } else 1 if name in {
            "updateLead", "bulkUpdateLeads", "updateContact", "updateNumber",
            "updateMember", "moveAppointment", "updateAppointment", "sendMessage",
        } else None
        if object_at is not None and (
            len(args) <= object_at or not isinstance(args[object_at], dict)
        ):
            raise ValidationError("Ожидается объект параметров команды.")
        if name in {"upsertServices", "upsertStaff", "upsertFaq"} and (
            not args or not isinstance(args[0], list)
            or any(not isinstance(row, dict) for row in args[0])
        ):
            raise ValidationError("Ожидается список объектов.")
        return args


class AssistantTurnView(APIView):
    """Typed AI turn (AI 01–02): client sends text and ids only; the server runs the model and functions."""

    @extend_schema(
        request=OpenApiTypes.OBJECT,
        responses={200: OpenApiTypes.OBJECT, 409: OpenApiTypes.OBJECT, 429: OpenApiTypes.OBJECT, 503: OpenApiTypes.OBJECT},
    )
    def post(self, request):
        from .assistant import run_turn

        data = request.data if isinstance(request.data, dict) else {}
        return Response(
            run_turn(request.user, request.headers.get("X-Company-ID"), data)
        )


class CommandView(APIView):
    @extend_schema(request=CommandInput, responses=OpenApiTypes.OBJECT)
    @transaction.atomic
    def post(self, request, name):
        c = context(request)
        v = CommandInput(data=request.data, context={"name": name})
        v.is_valid(raise_exception=True)
        args = v.validated_data["args"]
        if name in [
            "setField",
            "upsertServices",
            "upsertStaff",
            "upsertFaq",
            "deleteRows",
            "bulkPrice",
            "answerUnanswered",
            "publishQuestionnaire",
            "rollbackQuestionnaire",
        ]:
            m.Company.objects.select_for_update().get(pk=c.company.pk)
        result = command(c, name, args)
        return Response(result)


def command(c, name, a):
    if name == "createLead":
        if a[0].get("sourceCallId"):
            s.obj(c, m.Call, a[0]["sourceCallId"])
        return serialize(
            s.new_lead(
                c,
                a[0],
                source="call" if a[0].get("sourceCallId") else "manual",
                source_id=a[0].get("sourceCallId"),
            )
        )
    if name == "updateLead":
        return serialize(s.update_lead(c, *a))
    if name == "bulkUpdateLeads":
        if len(a[0]) > 500:
            raise ValidationError("Не более 500 записей.")
        for id in a[0]:
            s.update_lead(c, id, a[1])
        return len(a[0])
    if name == "commentLead":
        s.demand(c, "edit_ops")
        lead = s.obj(c, m.Lead, a[0])
        text = serializers.CharField(min_length=1, max_length=2000).run_validation(a[1])
        event = m.LeadEvent.objects.create(
            company=c.company, lead=lead, actor=c.user, action="comment", comment=text
        )
        s.audit(c, "lead.comment", lead.pk, after={"eventId": str(event.pk)})
        return None
    if name in ["createContact", "updateContact"]:
        s.demand(c, "edit_ops")
        if name == "createContact":
            data = a[0]
            try:
                name_value = serializers.CharField(max_length=100).run_validation(data.get("name"))
                p = phone(serializers.CharField(max_length=40).run_validation(data.get("phone")))
                organization = serializers.CharField(max_length=160, allow_blank=True).run_validation(data.get("organization", ""))
                channels = serializers.ListField(
                    child=serializers.ChoiceField(choices=["phone", "telegram", "whatsapp", "instagram", "facebook", "widget"]),
                    allow_empty=False, max_length=6,
                ).run_validation(data.get("channels", ["phone"]))
            except ValidationError as exc:
                detail = exc.detail
                if isinstance(detail, list):
                    detail = " ".join(str(item) for item in detail)
                else:
                    detail = "Проверьте имя, телефон, компанию и способы связи."
                raise ValidationError({"detail": str(detail)}) from exc
            existing = m.Contact.objects.filter(company=c.company, phone=p).first()
            if existing:
                if not s.rows(c, m.Contact).filter(pk=existing.pk).exists():
                    raise NotFound("Контакт недоступен.")
                raise ValidationError({"detail": "Контакт с таким номером уже существует."})
            result = s.save(c, m.Contact, {
                "name": name_value, "phone": p, "organization": organization,
                "channels": list(dict.fromkeys(channels)),
            }, created_by=c.user)
            s.audit(c, "contact.create", result.pk)
            return serialize(result)
        return serialize(s.save(c, m.Contact, a[1], s.obj(c, m.Contact, a[0])))
    if name == "mergeContacts":
        s.demand(c, "owner")
        # The destructive legacy command has been retired. Merge requires an
        # actor- and tenant-bound preview on the business CRM route.
        raise ValidationError("Используйте предварительный просмотр объединения контактов.")
    if name in ["eraseContact", "eraseByPhone"]:
        s.demand(c, "owner")
        contact = (
            s.obj(c, m.Contact, a[0], True)
            if name == "eraseContact"
            else m.Contact.objects.select_for_update().filter(company=c.company, phone=phone(a[0])).first()
        )
        if not contact:
            raise NotFound()
        m.Call.objects.filter(company=c.company, contact=contact).update(
            caller="", summary="", turns=[], tool_calls=[]
        )
        m.Lead.objects.filter(company=c.company, contact=contact).update(payload={})
        m.Message.objects.filter(
            company=c.company, conversation__contact=contact
        ).delete()
        m.Conversation.objects.filter(company=c.company, contact=contact).update(
            last_message="", dialog_state={}
        )
        remove_delivery_state(c.company, contact)
        if contact.phone:
            m.Waitlist.objects.filter(
                company=c.company, contact_phone=contact.phone
            ).update(contact_name="", contact_phone="", status="removed")
            m.Ticket.objects.filter(company=c.company, contact_phone=contact.phone).update(
                contact_name="", contact_phone=""
            )
        for lead in m.Lead.objects.filter(company=c.company, contact=contact):
            lead.events.update(before=None, after=None, comment="")
        s.audit(c, "contact.erase", contact.pk)
        contact.delete()
        return None
    if name == "setField":
        s.demand(c, "kb")
        from . import business_knowledge as kb
        value = kb.validate_field(a[0], a[1])
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        q = s.draft(c.company)
        if value in [None, ""]:
            q.fields.pop(a[0], None)
        else:
            q.fields[a[0]] = value
        if isinstance(q.fields.get(kb.NA_KEY),dict):
            q.fields[kb.NA_KEY].pop(a[0],None)
        q.save(update_fields=["fields"])
        if a[0] in [
            "branch.address",
            "branch.landmarks",
            "branch.hours",
            "branch.phones",
        ]:
            branch = (
                m.Branch.objects.filter(company=c.company, archived_at__isnull=True)
                .order_by("created_at")
                .first()
            )
            if not branch:
                branch = m.Branch.objects.create(
                    company=c.company, name="Основной филиал"
                )
            key = a[0].split(".")[1]
            normalized = value
            if key == "phones":
                values = (
                    value if isinstance(value, list) else str(value or "").split("\n")
                )
                normalized = [phone(p.strip()) for p in values if p.strip()]
            elif key == "hours":
                normalized = value or {}
            else:
                normalized = value or ""
            setattr(branch, key, normalized)
            branch.save()
        s.audit(c, "kb.field", a[0])
        return {"completeness": s.kb_state(c)["draft"]["completeness"]}
    if name in ["upsertServices", "upsertStaff", "upsertFaq"]:
        s.demand(c, "kb")
        model = {
            "upsertServices": m.Service,
            "upsertStaff": m.Staff,
            "upsertFaq": m.Faq,
        }[name]
        if len(a[0]) > 500:
            raise ValidationError("Не более 500 строк.")
        out = []
        for data in a[0]:
            id = data.get("id")
            instance = s.obj(c, model, id) if id else None
            out.append(serialize(s.save(c, model, data, instance)))
        s.audit(c, "kb.table", model.__name__)
        return out
    if name == "deleteRows":
        s.demand(c, "kb")
        model = {"services": m.Service, "staff": m.Staff, "faq": m.Faq}.get(a[0])
        if not model:
            raise ValidationError("Неизвестная таблица.")
        for id in a[1]:
            s.obj(c, model, id).delete()
        return None
    if name == "bulkPrice":
        s.demand(c, "kb")
        pct = serializers.FloatField(min_value=-100, max_value=1000).run_validation(
            a[1]
        )
        for id in a[0]:
            service = s.obj(c, m.Service, id)
            for key in ["price_min", "price_max"]:
                if getattr(service, key) is not None:
                    setattr(
                        service, key, round(getattr(service, key) * (1 + pct / 100))
                    )
            service.save()
        return None
    if name == "answerUnanswered":
        s.demand(c, "kb")
        uq = s.obj(c, m.Unanswered, a[0])
        s.save(c, m.Faq, dict(question=uq.text, shortAnswer=a[1]))
        uq.resolved = True
        uq.save()
        return None
    if name == "publishQuestionnaire":
        return s.publish(c)
    if name == "rollbackQuestionnaire":
        return s.publish(c, a[0])
    if name == "runQuestionCheck":
        s.demand(c, "kb")
        state = s.kb_state(c)
        return [
            {
                "q": f["label"],
                "ok": bool(state["fields"].get(f["key"])),
                "answer": str(state["fields"].get(f["key"]) or ""),
            }
            for b in s.BLOCKS
            for f in b["fields"]
            if f["level"] == "required"
        ]
    if name == "setAiMode":
        s.demand(c, "ai")
        mode = serializers.ChoiceField(
            choices=["on", "leads_only", "all_human", "off"]
        ).run_validation(a[0])
        # Use the same admission rules as the voice gateway, except for the
        # current AI mode: this command is precisely how the owner changes it.
        from .telephony import admission_reasons
        from django.core.cache import cache

        c.company = m.Company.objects.select_for_update().get(pk=c.company.pk)
        if mode != "off":
            from .platform5.plans_guard import ensure_capability
            ensure_capability(c.company.pk,"assistantModes",mode,lock=False)
        if mode in ["on", "leads_only"]:
            reasons, _, subscription = admission_reasons(c.company)
            reasons = [reason for reason in reasons if reason != "ai_off"]
            if not subscription or not subscription.lines_total:
                reasons.append("no_paid_lines")
            if not m.PhoneNumber.objects.filter(company=c.company, lines__gt=0).exclude(trunk_id="").exists():
                reasons.append("no_phone")
            messages = {
                "company_inactive": "Компания не активирована.",
                "moderation_pending": "Требуется одобрение модератора.",
                "billing_inactive": "Необходимо оплатить действующий тариф.",
                "kb_incomplete": "Опубликуйте анкету с заполнением не ниже 70%.",
                "no_paid_lines": "На тарифе нет доступных линий.",
                "no_phone": "Подключите телефонный номер и SIP-транк.",
            }
            if reasons:
                raise ValidationError({
                    "detail": "AI не включён: " + " ".join(messages[reason] for reason in reasons),
                    "reasons": reasons,
                })
        c.company.ai_mode = mode
        c.company.save(update_fields=["ai_mode"])
        company_id = c.company.pk
        transaction.on_commit(lambda: cache.delete(tenant_cache_key(company_id, "voice-admission")), robust=True)
        s.audit(c, "ai.mode", c.company.pk, after={"mode": mode})
        return c.company.ai_mode
    if name == "updateAssistant":
        s.demand(c, "publish")
        data = a[0]
        if data.get("mode") and data["mode"]!="off":
            from .platform5.plans_guard import ensure_capability
            ensure_capability(c.company.pk,"assistantModes",data["mode"])
        allowed = set(s.DEFAULT_ASSISTANT)
        if set(data) - allowed:
            raise ValidationError("Неизвестная настройка.")
        if "salesScript" in data:
            if not isinstance(data["salesScript"], str) or len(data["salesScript"].strip()) > 2000:
                raise ValidationError({"salesScript": "Скрипт продаж должен быть текстом до 2000 символов."})
            data["salesScript"] = data["salesScript"].strip()
        if "greeting" in data and not re.search(
            r"AI|ИИ|виртуальн|искусствен", data["greeting"], re.I
        ):
            raise ValidationError("В приветствии обязательно раскрытие AI.")
        if data.get("mode") in ["booking", "semi"]:
            raise ValidationError(
                "Автоматическая запись для частного бизнеса — фаза 2."
            )
        obj, _ = m.Assistant.objects.get_or_create(company=c.company)
        obj.settings = {**obj.settings, **data}
        obj.save()
        s.audit(c, "assistant.update", obj.pk)
        return None
    if name == "updateCompany":
        from .organization import CompanyInput, prepare

        s.demand(c, "edit_ops")
        if c.member.role == "admin" and set(a[0]) - {"name", "timezone", "currency"}:
            raise PermissionDenied("Администратор может менять только общие сведения компании.")
        data = prepare(CompanyInput, a[0], partial=True)
        for key, val in data.items():
            setattr(c.company, key, val)
        if data:
            c.company.save(update_fields=list(data))
            s.audit(c, "company.update", c.company.pk, after={"fields": sorted(data)})
        return None
    if name == "updateNumber":
        demand_number_manager(c)
        number = s.obj(c, m.PhoneNumber, a[0], True)
        payload = number_payload(a[1])
        if "e164" in payload and payload["e164"] != number.e164 and m.Call.objects.filter(company=c.company, number=number).exists():
            raise ValidationError("Номер с историей звонков нельзя заменить. Добавьте новый номер.")
        updated = s.save(
                c,
                m.PhoneNumber,
                payload,
                number,
                readonly=["lines", "kind", "trunk_id", "forwarding_destination", "forwarding_operator", "forwarding_template"],
            )
        s.audit(c, "number.update", updated.pk)
        return public_number(c, updated)
    if name == "createNumber":
        demand_number_manager(c)
        from .platform5.plans_guard import ensure_limit
        ensure_limit(c.company.pk,"numbers")
        number = s.save(c, m.PhoneNumber, number_payload(a[0], True),
                        readonly=["lines", "kind", "trunk_id", "forwarding_destination", "forwarding_operator", "forwarding_template"])
        s.audit(c, "number.create", number.pk)
        return public_number(c, number)
    if name == "deleteNumber":
        demand_number_manager(c)
        number = s.obj(c, m.PhoneNumber, a[0], True)
        if m.Call.objects.filter(company=c.company, number=number).exists():
            raise ValidationError("Номер с историей звонков нельзя удалить. Обратитесь к администратору телефонии.")
        number.delete()
        s.audit(c, "number.delete", a[0])
        return None
    if name in ["updateMember", "disableMember"]:
        from .organization import MemberInput, change_member, owner_context, prepare, revoke_member

        c = owner_context(c, lock=True)
        member = s.obj(c, m.Membership, a[0], True)
        if member.role == "owner" or member.user_id == c.user.pk:
            raise ValidationError("Собственника нельзя изменить этим действием.")
        if name == "disableMember":
            replacement = a[1] if len(a) > 1 else None
            revoke_member(c, member, replacement=replacement)
            s.audit(c, "team.update", member.pk, before={"role": member.role}, after={"active": False})
        else:
            change_member(c, member, prepare(MemberInput, a[1], partial=True))
        return None
    if name == "inviteMember":
        from .organization import InviteInput, new_invitation, owner_context, prepare

        c = owner_context(c, lock=True)
        data = prepare(InviteInput, {
            "email": a[0].get("contact"), "role": a[0].get("role"),
            **({"branchIds": a[0]["branchIds"]} if "branchIds" in a[0] else {}),
        })
        return new_invitation(c, data["email"], data["role"], data.get("branchIds", []))

    if name == "setOverage":
        s.demand(c, "owner")
        sub = (
            m.Subscription.objects.filter(company=c.company)
            .order_by("-period_start")
            .first()
        )
        if not sub:
            raise ValidationError("Тариф ещё не назначен.")
        sub.overage_policy = serializers.ChoiceField(
            choices=["pay", "stop_ai"]
        ).run_validation(a[0])
        sub.overage_cap_minor = a[1] if len(a) > 1 else None
        sub.full_clean()
        sub.save()
        return None
    if name == "buyMinutes":
        raise ValidationError(
            "Пакет минут подключает суперадминистратор после оплаты счёта."
        )
    if name == "markNotificationsRead":
        qs = m.Notification.objects.filter(company=c.company).filter(
            Q(user=c.user) | Q(user=None)
        )
        if a and a[0]:
            qs = qs.filter(pk__in=a[0])
        qs.update(read_at=timezone.now())
        return None
    if name == "setNotificationPref":
        if str(c.user.pk) != a[0]:
            raise PermissionDenied()
        p, _ = m.Preference.objects.get_or_create(
            company=c.company, user=c.user, kind=a[1]
        )
        ch = serializers.ChoiceField(
            choices=["app", "email", "telegram", "push"]
        ).run_validation(a[2])
        p.channels = list(
            (set(p.channels) | {ch}) if a[3] else (set(p.channels) - {ch})
        )
        p.save()
        return None
    if name in ["rateCall", "markCallback"]:
        s.demand(c, "ops")
        call = s.obj(c, m.Call, a[0])
        if name == "rateCall":
            call.rating = serializers.ChoiceField(choices=[-1, 1]).run_validation(a[1])
            call.rating_reason = (
                serializers.CharField(min_length=2, max_length=200).run_validation(a[2])
                if call.rating == -1
                else ""
            )
        else:
            call.callback_done_at = timezone.now()
        call.save()
        return None
    if name == "createAppointment":
        return serialize(s.book(c, a[0]))
    if name == "moveAppointment":
        return serialize(s.book(c, a[1], a[0]))
    if name == "updateAppointment":
        return serialize(s.book(c, a[1], a[0]))
    if name == "setAppointmentStatus":
        from .business_calendar import BookingState, checked, set_status
        s.demand(c, "edit_ops")
        if len(a) != 2:
            raise ValidationError({"args": "Укажите идентификатор и решение по записи."})
        appt = s.obj(c, m.Appointment, a[0])
        # Keep the snapshot inside the decision: old servers reject an object
        # as a status, whereas they silently ignore additional arguments.
        if isinstance(a[1], dict):
            data = checked(BookingState, a[1])
            if "expected" not in data:
                raise ValidationError({"expected": "Передайте просмотренный снимок записи."})
            state, expected = data["status"], data["expected"]
        else:
            state = BookingState().fields["status"].run_validation(a[1])
            expected = None
        return serialize(set_status(c, appt.pk, state, expected=expected))
    if name in {"addToWaitlist", "offerToNext", "cancelTicket", "resolveOffer"}:
        raise NotFound("Талоны и лист ожидания доступны в модуле поликлиники.")
    if name in [
        "takeChat",
        "returnToAi",
        "setDraftMode",
        "closeChat",
        "markRead",
        "sendMessage",
        "approveDraft",
        "createLeadFromChat",
    ]:
        return chat_command(c, name, a)
    if name == "simulateClientMessage":
        from django.conf import settings
        if not settings.DEBUG:
            raise PermissionDenied("Симуляция доступна только для локальной разработки.")
        s.demand(c, "ops")
        m.Company.objects.select_for_update().get(pk=c.company.pk)
        data = a[0]
        conv = (
            s.obj(c, m.Conversation, data["conversationId"], True)
            if data.get("conversationId")
            else m.Conversation.objects.create(
                company=c.company, channel=data["channel"], assignee=c.user
            )
        )
        text = serializers.CharField(min_length=1, max_length=1000).run_validation(
            data["body"]
        )
        conv=receive(c,conv,text)
        return serialize(conv)
    if name == "requestExport":
        s.demand(c, "owner")
        s.audit(c, "data.export", c.company.pk)
        return {"url": "/api/backend-export"}
    raise ValidationError(
        "Функция требует внешнего провайдера или относится к следующей фазе MVP."
    )


def receive(c, conv, text):
    from .communications.inbox import ingest, thread_for

    binding=thread_for(conv)
    result,_,_=ingest(c.company.pk,conv.channel,binding.thread_key,str(uuid.uuid4()),text,
                      contact_id=conv.contact_id)
    return result


def chat_command(c, name, a):
    from .communications import inbox
    from .communications.models_inbox import InboxRead

    s.demand(c, "ops")
    if name == "createLeadFromChat":
        m.Company.objects.select_for_update().get(pk=c.company.pk)
    conv = s.obj(c, m.Conversation, a[0], True)
    if name == "markRead":
        conv.unread=0
        conv.save(update_fields=["unread"])
        last=m.Message.objects.filter(company=c.company,conversation=conv).order_by("-created_at","-id").first()
        if last:
            InboxRead.objects.update_or_create(company=c.company,conversation=conv,user=c.user,defaults={"read_at":last.created_at})
    elif name in ("takeChat","returnToAi","closeChat"):
        inbox.change_conversation(c,conv,{"takeChat":"take","returnToAi":"release","closeChat":"close"}[name])
    elif name == "setDraftMode":
        if conv.state in ("operator","closed"):
            raise ValidationError("Сначала верните диалог в очередь.")
        before=(conv.state,conv.assignee_id)
        conv.state="draft" if a[1] else "ai"
        conv.save(update_fields=["state"])
        inbox.log_action(conv,"draft_mode",actor=c.user,previous=before)
    elif name == "createLeadFromChat":
        title=serializers.CharField(max_length=200).run_validation(a[1])
        row,_=inbox.lead_from_conversation(c,conv,title)
        return serialize(row)
    elif name in ("sendMessage","approveDraft"):
        if conv.channel in ("whatsapp","instagram","facebook") and (
            not conv.window_expires_at or conv.window_expires_at<=timezone.now()
        ):
            raise ValidationError("24-часовое окно закрыто. Подключите одобренные шаблоны провайдера.")
        if name=="approveDraft":
            draft=conv.messages.filter(company=c.company,pk=a[1],status="draft").first()
            if not draft:
                raise NotFound("Черновик не найден.")
            text=a[2] if len(a)>2 and a[2] else draft.body
        else:
            draft=None
            text=a[1]["body"]
        # Old callers don't have client-generated keys except approved drafts,
        # so use a stable key where available and retain backward compatibility.
        token=str(draft.pk) if draft else str(uuid.uuid4())
        msg,_=inbox.staff_reply(c,conv,token,text,require_transport=True)
        if draft:
            draft.delete()
        return {**serialize(msg),"status":inbox.status_of(msg)}
    return serialize(conv)


# Resource-oriented API for operators, integrations and OpenAPI clients.
RESOURCES = {
    "contacts": (m.Contact, "ops", []),
    "leads": (m.Lead, "ops", ["number", "source", "source_id", "closed_at"]),
    "branches": (m.Branch, "owner", []),
    "services": (m.Service, "kb", []),
    "staff": (m.Staff, "kb", []),
    "faq": (m.Faq, "kb", []),
    "resources": (m.Resource, "owner", []),
    "tickets": (m.Ticket, "edit_ops", ["contact_name", "contact_phone"]),
    "invoices": (m.Invoice, "billing", ["status"]),
    "calls": (
        m.Call,
        "ops",
        [
            "caller",
            "started_at",
            "duration_s",
            "billed_seconds",
            "kb_version",
            "turns",
            "tool_calls",
            "external_id",
        ],
    ),
}


RESOURCE_SEARCH = {
    m.Contact: ("name", "organization", "phone"),
    m.Lead: ("title",),
    m.Branch: ("name", "address"),
    m.Service: ("name", "description"),
    m.Staff: ("name",),
    m.Faq: ("question", "short_answer", "long_answer"),
    m.Resource: ("name",),
}


def make_viewset(model, access, readonly):
    base_serializer = serializer_for(model, readonly)
    if model is m.Ticket:
        class LegacyTicketRead(base_serializer):
            class Meta(base_serializer.Meta):
                exclude = ["company", "contact_name", "contact_phone"]
        base_serializer = LegacyTicketRead

    class ResourceViewSet(viewsets.ModelViewSet):
        serializer_class = base_serializer
        queryset = model.objects.none()
        lookup_value_converter = "uuid"
        # Branch writes go through the org API (validated archive, not hard delete).
        http_method_names = (["get", "head", "options"] if model in (m.Branch, m.Ticket)
                             else ["get", "post", "patch", "delete", "head", "options"])

        def get_queryset(self):
            if getattr(self, "swagger_fake_view", False):
                return model.objects.none()
            c = context(self.request)
            s.demand(c, access)
            rows = s.rows(c, model)
            if model is m.Branch:
                rows = rows.filter(archived_at__isnull=True)
            return rows.order_by("-created_at", "-pk")

        @extend_schema(parameters=[SEARCH_PARAMETER] if model in RESOURCE_SEARCH else [])
        def list(self, request, *args, **kwargs):
            # Set scope before the collection applies its table-local search.
            result = search_rows(request, self.get_queryset(), RESOURCE_SEARCH.get(model, ()))
            page = self.paginate_queryset(result)
            if page is not None:
                return self.get_paginated_response(self.get_serializer(page, many=True).data)
            return Response(self.get_serializer(result, many=True).data)

        def get_serializer_context(self):
            return {**super().get_serializer_context(), "company": self.request.company}

        @transaction.atomic
        def create(self, request, *args, **kwargs):
            c = context(request)
            s.demand(c, "edit_ops" if model in [m.Lead, m.Contact] else access)
            if model is m.Call:
                raise PermissionDenied(
                    "Звонки создаются подписанным событием телефонии."
                )
            if model is m.Invoice:
                raise PermissionDenied("Счета создаёт платформа.")
            if model is m.Lead:
                return Response(serialize(s.new_lead(c, request.data)), status=201)
            return super().create(request, *args, **kwargs)

        def perform_create(self, serializer):
            if model is m.Resource and str(serializer.validated_data.get("kind", "")).startswith("clinic_"):
                raise PermissionDenied("Создавайте клинические ресурсы в каталоге поликлиники.")
            kwargs = {"company": self.request.company}
            if model is m.Contact:
                kwargs["created_by"] = self.request.user
            if model is m.Service:
                # Share the catalogue lock with upsertServices and imports.
                m.Company.objects.select_for_update().get(pk=self.request.company.pk)
            instance = serializer.save(**kwargs)
            s.audit(self.request, "create", instance.pk)

        @transaction.atomic
        def partial_update(self, request, *args, **kwargs):
            c = context(request)
            s.demand(c, "edit_ops" if model is m.Contact else access)
            if model is m.Service:
                m.Company.objects.select_for_update().get(pk=c.company.pk)
            if model is m.Invoice:
                raise PermissionDenied("Счета изменяет только платформа.")
            if model is m.Lead:
                return Response(serialize(s.update_lead(c, kwargs["pk"], request.data)))
            if model is m.Call and c.member.role == "staff":
                for key in ("assigneeId", "assignee_id", "assignee"):
                    assignee = request.data.get(key)
                    if assignee is not None and str(assignee) != str(c.user.pk):
                        raise PermissionDenied("Нельзя назначать звонки другому сотруднику.")
                for key in ("contactId", "contact_id", "contact"):
                    if request.data.get(key):
                        s.obj(c, m.Contact, request.data[key])
            return super().partial_update(request, *args, **kwargs)

        def perform_update(self, serializer):
            if model is m.Resource and (serializer.instance.kind.startswith("clinic_")
                                        or str(serializer.validated_data.get("kind", "")).startswith("clinic_")):
                raise PermissionDenied("Изменяйте клинический ресурс через каталог поликлиники.")
            instance = serializer.save()
            s.audit(self.request, "update", instance.pk)

        def perform_destroy(self, instance):
            s.demand(self.request, "owner")
            if model is m.Contact:
                # All public owner erasures share the transactional cleanup policy.
                with transaction.atomic():
                    command(self.request, "eraseContact", [str(instance.pk)])
                return
            if model in [m.Call, m.Invoice] or (model is m.Resource and instance.kind.startswith("clinic_")):
                raise PermissionDenied("Удаление запрещено.")
            if model is m.Lead:
                with transaction.atomic():
                    row = s.obj(self.request, m.Lead, instance.pk, True)
                    s.audit(self.request, "lead.delete", row.pk, before=s.lead_snapshot(row))
                    row.delete()
                return
            s.audit(self.request, "delete", instance.pk)
            instance.delete()

    ResourceViewSet.__name__ = model.__name__ + "ViewSet"
    return ResourceViewSet


@extend_schema(responses=OpenApiTypes.OBJECT)
class HealthView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        return Response({"status": "ok"})


@extend_schema(responses=OpenApiTypes.OBJECT)
class ReadinessView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request):
        from django.conf import settings
        from django.core.cache import cache
        from django.db import connection

        checks = {}
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT 1")
            checks["database"] = "ok"
            if settings.REQUIRE_RESTRICTED_RUNTIME_DB:
                checks["tenantDatabase"] = "unsafe" if runtime_database_issues(connection) else "ok"
        except Exception:
            checks["database"] = "unavailable"
        try:
            key = "readiness:cache"
            cache.set(key, "ok", timeout=5)
            checks["cache"] = "ok" if cache.get(key) == "ok" else "unavailable"
        except Exception:
            checks["cache"] = "unavailable"
        from .release_identity import release_identity
        commit, release_check = release_identity()
        if release_check is not None:
            checks["releaseIdentity"] = release_check
        ready = all(value == "ok" for value in checks.values())
        return Response(
            {
                "status": "ready" if ready else "degraded",
                "checks": checks,
                "backendCommit": commit,
                "audioStorageEnabled": settings.AUDIO_STORAGE_ENABLED,
                "providersConfigured": False,
            },
            status=200 if ready else 503,
        )


@extend_schema(responses=OpenApiTypes.OBJECT)
class ExportView(APIView):
    def get(self, request):
        c = context(request)
        s.demand(c, "owner")
        s.audit(c, "data.export", c.company.pk)
        payload = {"company": serialize(c.company)}
        for key, model in [
            ("contacts", m.Contact),
            ("leads", m.Lead),
            ("calls", m.Call),
            ("conversations", m.Conversation),
            ("messages", m.Message),
            ("appointments", m.Appointment),
            ("waitlist", m.Waitlist),
            ("questionnaires", m.Questionnaire),
        ]:
            payload[key] = serialize(model.objects.filter(company=c.company), True)
        return Response(
            payload,
            headers={
                "Content-Disposition": 'attachment; filename="all-manager-export.json"'
            },
        )


@extend_schema(request=OpenApiTypes.OBJECT, responses=OpenApiTypes.OBJECT)
class ProviderEventView(APIView):
    """Normalized gateway boundary. Signature binds tenant, event ID and payload."""

    permission_classes = [AllowAny]
    authentication_classes = []

    @transaction.atomic
    def post(self, request):
        import hmac, time
        from django.conf import settings

        secret = settings.WEBHOOK_SECRET
        if not secret:
            return Response({"detail": "provider_not_configured"}, status=503)
        timestamp = request.headers.get("X-Webhook-Timestamp", "")
        signature = request.headers.get("X-Webhook-Signature", "")
        try:
            if abs(time.time() - int(timestamp)) > 300:
                raise ValueError()
        except ValueError:
            raise PermissionDenied("Неверная подпись.")
        raw = request._request.body
        expected = hmac.new(
            secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256
        ).hexdigest()
        if not hmac.compare_digest(signature, expected):
            raise PermissionDenied("Неверная подпись.")
        data = request.data
        if not isinstance(data, dict):
            raise ValidationError("Ожидается JSON-объект события.")
        try:
            uuid.UUID(str(data.get("companyId")))
        except ValueError:
            raise NotFound()
        set_tenant(data["companyId"])
        company = (m.Company.objects.select_for_update()
                   .filter(pk=data.get("companyId"), archived_at__isnull=True)
                   .exclude(status__in=("closed", "suspended")).first())
        if not company:
            raise NotFound()
        set_tenant(company.pk)
        event_id = serializers.CharField(min_length=1, max_length=180).run_validation(
            data.get("eventId")
        )
        job, created = m.Outbox.objects.get_or_create(
            company=company,
            idempotency_key=f"provider:{company.pk}:{event_id}",
            defaults={"kind": "provider_event", "status": "processed"},
        )
        if not created:
            return Response({"duplicate": True})
        kind = data.get("kind")
        if kind == "chat.inbound":
            from .communications.inbox import ingest
            channel=serializers.ChoiceField(choices=("widget","telegram")).run_validation(data.get("channel"))
            external=serializers.CharField(min_length=1,max_length=200).run_validation(data.get("externalId"))
            text=serializers.CharField(min_length=1,max_length=4000).run_validation(data.get("body"))
            contact=None
            if data.get("verifiedPhone"):
                contact,_=m.Contact.objects.get_or_create(company=company,phone=phone(data["verifiedPhone"]),
                    defaults={"channels":[channel]})
                from .business_crm import canonical_contact
                contact=canonical_contact(company,contact)
                if channel not in contact.channels:
                    contact.channels=[*contact.channels,channel]
                    contact.save(update_fields=["channels"])
            conv,_,created=ingest(company.pk,channel,external,event_id,text,contact_id=contact.pk if contact else None)
            return Response({"conversationId":str(conv.pk)},status=201 if created else 200)
        if kind == "call.ended":
            external = serializers.CharField(
                min_length=1, max_length=200
            ).run_validation(data.get("externalId"))
            duration = serializers.IntegerField(
                min_value=0, max_value=86400
            ).run_validation(data.get("durationS"))
            call, created = m.Call.objects.get_or_create(
                company=company,
                external_id=external,
                defaults={
                    "caller": phone(data.get("caller", "")),
                    "duration_s": duration,
                    "billed_seconds": ((duration + 14) // 15) * 15,
                    "ended_at": timezone.now(),
                    "started_at": timezone.now() - timedelta(seconds=duration),
                    "summary": str(data.get("summary", ""))[:5000],
                    "kb_version": data.get("kbVersion"),
                    "outcome": data.get("outcome", "no_result"),
                },
            )
            return Response(
                {"callId": str(call.pk), "duplicate": not created},
                status=201 if created else 200,
            )
        raise ValidationError("Неизвестный тип события.")


@extend_schema(request=None, responses={410: OpenApiTypes.OBJECT})
class AcceptInvitationView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def post(self, request):
        # Preserve route discovery, not an unauthenticated account-creation path.
        return Response(
            {"detail": "Войдите с подтверждённым email и откройте ссылку приглашения заново."},
            status=410,
        )


def staff_realtime_objects(c, events):
    """Resolve access using the same *current* CRM/calendar scopes as normal reads."""
    models_by_key = {"lead": m.Lead, "call": m.Call, "conversation": m.Conversation,
                     "appointment": m.Appointment}
    ids = {key: set() for key in models_by_key}
    for event in events:
        for key in models_by_key:
            obj = event.payload.get(key)
            if isinstance(obj, dict) and obj.get("id"):
                ids[key].add(obj["id"])
    return {key: {str(pk) for pk in s.rows(c, model).filter(pk__in=ids[key])
                  .values_list("pk", flat=True)} if ids[key] else set()
            for key, model in models_by_key.items()}


@extend_schema(responses=OpenApiTypes.OBJECT)
class EventsView(APIView):
    def get(self, request):
        c = context(request)
        qs = m.RealtimeEvent.objects.filter(company=c.company)
        if "after" not in request.query_params:
            return Response(
                {"cursor": qs.aggregate(n=Max("id"))["n"] or 0, "events": []}
            )
        cursor = request.query_params["after"]
        if not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 19:
            raise ValidationError({"after": "Неверный курсор."})
        after = int(cursor)
        if after > 2**63 - 1:
            raise ValidationError({"after": "Неверный курсор."})
        events = list(qs.filter(id__gt=after).order_by("id")[:100])
        visible = []
        allowed = staff_realtime_objects(c, events) if c.member.role == "staff" else {}
        for event in events:
            payload = event.payload
            kind = payload.get("type", "")
            if c.member.role == "accountant" and kind != "notification":
                continue
            if c.member.role == "staff":
                key = {"lead.created": "lead", "lead.updated": "lead", "call.created": "call",
                       "conversation.updated": "conversation", "message.created": "conversation",
                       "appointment.changed": "appointment"}.get(kind)
                if key:
                    entity = payload.get(key) or {}
                    if entity.get("id") not in allowed[key]:
                        continue
                    if key != "appointment" and entity.get("assigneeId") != str(c.user.pk):
                        continue
                elif kind not in {"waitlist.changed", "company.ai_mode", "notification"}:
                    continue
            if kind == "notification":
                if (
                    not m.Notification.objects.filter(
                        company=c.company, pk=payload["notification"]["id"]
                    )
                    .filter(Q(user=None) | Q(user=c.user))
                    .exists()
                ):
                    continue
            if kind == "call.created" and isinstance(payload.get("call"), dict):
                # Events persisted before the serializer change may carry old fields.
                private = CALL_INTERNAL | {camel(field) for field in CALL_INTERNAL}
                payload = {**payload, "call": {k: v for k, v in payload["call"].items() if k not in private}}
            visible.append(payload)
        return Response(
            {"cursor": events[-1].id if events else after, "events": visible}
        )
