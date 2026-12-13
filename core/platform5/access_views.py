"""Expose only field-by-field operational projections to MFA-verified platform staff."""
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Count, F, Q
from django.utils import timezone
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from core import models as m
from core.communications.models_delivery import CommunicationsWorkerHeartbeat, DeliveryJob
from core.platform_access import DEPARTMENTS, platform_roles, set_departments
from .access import (CAPABILITIES, OWNER, _setting, audit_internal, company_directory,
                     company_scope, require_internal)
from .access_models import PlatformConsoleRevision, PlatformIncident, PlatformOperationAudit

STATUSES = ("onboarding", "moderation", "active", "suspended", "closed")


def result_schema(name, field):
    return inline_serializer(name=f"PlatformControl{name}Response", fields={"result": field})


def nested_schema(name, **fields):
    return inline_serializer(name=f"PlatformControl{name}", fields=fields)


def strings():
    return serializers.ListField(child=serializers.CharField())


class ControlCompanyOutput(serializers.Serializer):
    id = serializers.UUIDField()
    name = serializers.CharField()
    sphere = serializers.CharField()
    status = serializers.CharField()
    createdAt = serializers.DateTimeField()
    archived = serializers.BooleanField()


class ControlAccountOutput(serializers.Serializer):
    id = serializers.IntegerField()
    username = serializers.CharField()
    active = serializers.BooleanField()
    staff = serializers.BooleanField()
    roles = serializers.ListField(child=serializers.CharField(), required=False)


class ControlWorkerOutput(serializers.Serializer):
    name = serializers.CharField()
    checked_at = serializers.DateTimeField()
    failed_count = serializers.IntegerField()
    processed_count = serializers.IntegerField()


class IncidentResult(serializers.Serializer):
    id = serializers.UUIDField()
    signalKey = serializers.CharField(source="signal_key")
    component = serializers.ChoiceField(choices=PlatformIncident.COMPONENTS)
    severity = serializers.ChoiceField(choices=PlatformIncident.SEVERITIES)
    status = serializers.ChoiceField(choices=PlatformIncident.STATUSES)
    version = serializers.IntegerField()
    createdAt = serializers.DateTimeField(source="created_at")
    updatedAt = serializers.DateTimeField(source="updated_at")
    resolvedAt = serializers.DateTimeField(source="resolved_at", allow_null=True)


class ControlIncidentCounters(serializers.Serializer):
    open = serializers.IntegerField()
    inProgress = serializers.IntegerField()
    resolved = serializers.IntegerField()
    total = serializers.IntegerField()


class ControlAuditOutput(serializers.Serializer):
    actor_id = serializers.IntegerField()
    action = serializers.CharField()
    target_type = serializers.CharField()
    target_id = serializers.CharField()
    outcome = serializers.CharField()
    created_at = serializers.DateTimeField()


class ControlHistoryEventOutput(serializers.Serializer):
    action = serializers.CharField()
    created_at = serializers.DateTimeField()
    metadata = serializers.DictField(required=False)


class ControlMembershipOutput(serializers.Serializer):
    companyId = serializers.UUIDField()
    name = serializers.CharField()
    role = serializers.CharField()


class ControlIntegrationOutput(serializers.Serializer):
    key = serializers.CharField()
    status = serializers.CharField()
    errors24h = serializers.IntegerField()


class ControlQueueIssueOutput(serializers.Serializer):
    status = serializers.CharField()
    total = serializers.IntegerField()


SCHEMAS = {
    "me": result_schema("Me", nested_schema("Identity", roles=strings(), capabilities=strings(),
                                                tenantAccessGranted=serializers.BooleanField())),
    "dashboard": result_schema("Dashboard", nested_schema("Counters",
        companies=serializers.DictField(child=serializers.IntegerField(), required=False),
        companyCount=serializers.IntegerField(required=False), accountCount=serializers.IntegerField(required=False),
        activeAccountCount=serializers.IntegerField(required=False),
        incidentCounters=ControlIncidentCounters(required=False),
        incidentPreview=IncidentResult(many=True, required=False),
        supportCount=serializers.IntegerField(required=False), workers=ControlWorkerOutput(many=True, required=False))),
    "companies": result_schema("Companies", nested_schema("CompanyPage", items=ControlCompanyOutput(many=True),
                                                  nextOffset=serializers.IntegerField(allow_null=True))),
    "company": result_schema("Company", ControlCompanyOutput()),
    "assignment": result_schema("FinanceAssignment", nested_schema("AssignmentSnapshot",
        assigned=serializers.BooleanField(), planCode=serializers.CharField(required=False),
        planVersion=serializers.IntegerField(required=False), revision=serializers.IntegerField(required=False),
        active=serializers.BooleanField(required=False))),
    "history": result_schema("History", nested_schema("HistoryLists", tenantEvents=ControlHistoryEventOutput(many=True),
                                              statusChanges=ControlHistoryEventOutput(many=True))),
    "accounts": result_schema("Accounts", nested_schema("AccountList", items=ControlAccountOutput(many=True))),
    "memberships": result_schema("Memberships", nested_schema("MembershipList", items=ControlMembershipOutput(many=True))),
    "account": result_schema("Account", ControlAccountOutput()),
    "revoke": result_schema("Revoke", nested_schema("RevokeCount", revoked=serializers.IntegerField())),
    "roles": result_schema("Roles", nested_schema("DepartmentChange", roles=strings(),
                                              tenantAccessGranted=serializers.BooleanField())),
    "integrations": result_schema("Integrations", nested_schema("IntegrationHealth", items=ControlIntegrationOutput(many=True),
        errorCount=serializers.IntegerField(), queueIssues=ControlQueueIssueOutput(many=True), providerVerified=serializers.BooleanField())),
    "audit": result_schema("Audit", nested_schema("AuditList", items=ControlAuditOutput(many=True))),
}


class Reason(serializers.Serializer):
    reason = serializers.CharField(min_length=8, max_length=150)


class CompanyState(Reason):
    status = serializers.ChoiceField(choices=("active", "suspended", "moderation"))


class AccountState(Reason):
    active = serializers.BooleanField()


class Roles(Reason):
    roles = serializers.ListField(child=serializers.ChoiceField(choices=tuple(DEPARTMENTS)), max_length=5)


class Lookup(Reason):
    query = serializers.CharField(min_length=3, max_length=100)


class Scope(Reason):
    companyId = serializers.UUIDField()


class Listing(serializers.Serializer):
    limit = serializers.IntegerField(min_value=1, max_value=50, default=25)
    offset = serializers.IntegerField(min_value=0, max_value=10_000, default=0)
    query = serializers.CharField(max_length=100, required=False, allow_blank=True)
    status = serializers.ChoiceField(choices=STATUSES, required=False)


def parsed(serializer, data):
    s = serializer(data=data)
    s.is_valid(raise_exception=True)
    return s.validated_data


def output(value, *, status=200):
    response = Response({"result": value}, status=status)
    response["Cache-Control"] = "private, no-store"
    return response


def company_json(c):
    return {"id": str(c.id), "name": c.name, "sphere": c.sphere, "status": c.status,
            "createdAt": c.created_at, "archived": c.archived_at is not None}


def company_at(company_id, *, lock=False):
    qs = m.Company.objects
    if lock:
        qs = qs.select_for_update()
    c = qs.filter(pk=company_id).only("id", "name", "sphere", "status", "created_at", "archived_at").first()
    if c is None:
        raise NotFound()
    return c


def account_json(user, *, staff=False):
    result = {"id": user.pk, "username": user.get_username(), "active": user.is_active,
              "staff": user.is_staff}
    if staff:
        result["roles"] = platform_roles(user)
    return result


def account_target(user_id, *, lock=False):
    qs = get_user_model().objects
    if lock:
        qs = qs.select_for_update()
    user = qs.filter(pk=user_id).first()
    if user is None:
        raise NotFound()
    return user


def account_protected(actor, target):
    if target.pk == actor.pk or target.is_superuser:
        raise PermissionDenied("Изменение собственной учётной записи или владельца платформы недоступно.")


def revoke_account(user):
    now = timezone.now()
    count = m.AccessSession.objects.filter(user=user, revoked_at=None).update(revoked_at=now)
    profile, _ = m.AccountProfile.objects.get_or_create(user=user)
    m.AccountProfile.objects.filter(pk=profile.pk).update(admin_session_epoch=F("admin_session_epoch") + 1)
    return count


class InternalMe(APIView):
    @extend_schema(operation_id="stage5_control_me", responses=SCHEMAS["me"], tags=["Internal control"])
    def get(self, request):
        actor = require_internal(request, "control.open")
        roles = actor.platform_operation_roles
        return output({"roles": roles, "tenantAccessGranted": False,
                       "capabilities": sorted(key for key, allowed in CAPABILITIES.items() if allowed.intersection(roles))})


class InternalDashboard(APIView):
    @extend_schema(operation_id="stage5_control_dashboard", responses=SCHEMAS["dashboard"], tags=["Internal control"])
    def get(self, request):
        actor = require_internal(request, "control.open")
        roles = set(actor.platform_operation_roles)
        result = {}
        if roles & CAPABILITIES["company.directory"]:
            with company_directory():
                rows = list(m.Company.objects.values("status").annotate(total=Count("id")).order_by())
            result["companies"] = dict.fromkeys(STATUSES, 0) | {row["status"]: row["total"] for row in rows}
            result["companyCount"] = sum(row["total"] for row in rows)
        if roles & {OWNER, "support"}:
            result.update(get_user_model().objects.aggregate(accountCount=Count("pk"),
                                                              activeAccountCount=Count("pk", filter=Q(is_active=True))))
            from django.apps import apps
            try:
                support = apps.get_model("core", "SupportIndex")
            except LookupError:
                pass
            else:
                result["supportCount"] = support.objects.count()
        if roles & CAPABILITIES["incidents.inspect"]:
            result["incidentCounters"] = PlatformIncident.counters()
            # A rollout can only narrow an existing read permission. The
            # registry and its counters never depend on this optional preview.
            prefs = PlatformConsoleRevision.current()
            if prefs.incident_preview_enabled and (OWNER in roles or prefs.incident_preview_audience == "operators"):
                recent = PlatformIncident.objects.exclude(status="resolved").order_by("-created_at", "-id")
                result["incidentPreview"] = IncidentResult(recent[:prefs.incident_preview_limit], many=True).data
        if roles & CAPABILITIES["control.errors"]:
            # Aggregate operational facts only; no tickets, provider payloads or tracebacks.
            result["workers"] = list(CommunicationsWorkerHeartbeat.objects.order_by("name")
                                     .values("name", "checked_at", "failed_count", "processed_count")[:20])
        return output(result)


class InternalCompanies(APIView):
    @extend_schema(parameters=[Listing], operation_id="stage5_control_company_list", responses=SCHEMAS["companies"], tags=["Internal control"])
    def get(self, request):
        require_internal(request, "company.directory")
        v = parsed(Listing, request.query_params)
        with company_directory():
            qs = m.Company.objects.order_by("name", "id").only("id", "name", "sphere", "status", "created_at", "archived_at")
            if v.get("query"):
                qs = qs.filter(name__icontains=v["query"])
            if v.get("status"):
                qs = qs.filter(status=v["status"])
            rows = list(qs[v["offset"]:v["offset"] + v["limit"] + 1])
        return output({"items": [company_json(c) for c in rows[:v["limit"]]],
                       "nextOffset": v["offset"] + v["limit"] if len(rows) > v["limit"] else None})


class InternalCompany(APIView):
    @extend_schema(operation_id="stage5_control_company_detail", responses=SCHEMAS["company"], tags=["Internal control"])
    def get(self, request, company_id):
        require_internal(request, "company.directory")
        with company_scope(company_id):
            return output(company_json(company_at(company_id)))

    @extend_schema(request=CompanyState, operation_id="stage5_control_company_status", responses=SCHEMAS["company"], tags=["Internal control"])
    @transaction.atomic
    def patch(self, request, company_id):
        v = parsed(CompanyState, request.data)
        actor = require_internal(request, "company.status", reason=v["reason"])
        with company_scope(company_id):
            c = company_at(company_id, lock=True)
            if c.archived_at or c.status == "closed":
                raise PermissionDenied("Закрытая или архивная компания здесь не изменяется.")
            before = c.status
            if (before, v["status"]) not in {("active", "suspended"), ("suspended", "active")}:
                raise PermissionDenied("Разрешены блокировка активной компании и разблокировка; решение модерации принимается отдельно.")
            if v["status"] == "active":
                from django.apps import apps
                try:
                    review = apps.get_model("core", "ModerationQueue")
                except LookupError:
                    review = None
                if review and review.objects.filter(company_id=c.pk, state__in=(
                        "queued", "changes_requested", "rejected", "blocked")).exists():
                    raise PermissionDenied("Разблокировку выполняет процедура модерации.")
            c.status = v["status"]
            c.save(update_fields=["status"])
            audit_internal(actor, "company.status", target_type="company", target_id=c.pk,
                           metadata={"before": before, "after": c.status})
            return output(company_json(c))


class CompanyHistory(APIView):
    @extend_schema(request=Reason, operation_id="stage5_control_company_history", responses=SCHEMAS["history"], tags=["Internal control"])
    @transaction.atomic
    def post(self, request, company_id):
        v = parsed(Reason, request.data)
        actor = require_internal(request, "company.history", reason=v["reason"])
        with company_scope(company_id):
            company_at(company_id)
            items = list(m.Audit.objects.filter(company_id=company_id).order_by("-created_at", "-pk")
                         .values("action", "created_at")[:25])
        status = list(PlatformOperationAudit.objects.filter(target_type="company", target_id=str(company_id),
                      action="company.status").order_by("-created_at")
                      .values("action", "created_at", "metadata")[:25])
        audit_internal(actor, "company.history.read", target_type="company", target_id=company_id)
        return output({"tenantEvents": items, "statusChanges": status})


class InternalAccounts(APIView):
    @extend_schema(request=Lookup, operation_id="stage5_control_account_lookup", responses=SCHEMAS["accounts"], tags=["Internal control"])
    @transaction.atomic
    def post(self, request):
        v = parsed(Lookup, request.data)
        actor = require_internal(request, "account.directory", reason=v["reason"])
        qs = get_user_model().objects.filter(username__icontains=v["query"]).order_by("username", "pk")
        owner_scope = OWNER in actor.platform_operation_roles
        if not owner_scope:
            qs = qs.filter(is_staff=False, is_superuser=False)
        rows = [account_json(u, staff=owner_scope) for u in qs[:25]]
        # The lookup text may itself be personal data. Keep only the bounded result count.
        audit_internal(actor, "account.directory.read", target_type="account_directory", target_id="-",
                       metadata={"returned": len(rows)})
        return output({"items": rows})


class AccountMemberships(APIView):
    @extend_schema(request=Reason, operation_id="stage5_control_account_memberships", responses=SCHEMAS["memberships"], tags=["Internal control"])
    @transaction.atomic
    def post(self, request, user_id):
        v = parsed(Reason, request.data)
        actor = require_internal(request, "account.memberships", reason=v["reason"])
        target = account_target(user_id)
        if (target.is_staff or target.is_superuser) and OWNER not in actor.platform_operation_roles:
            raise PermissionDenied("Внутренние аккаунты видит только владелец платформы.")
        with _setting("app.platform5_membership_user", user_id), company_directory():
            rows = list(m.Membership.objects.filter(user_id=user_id, removed_at=None, disabled_at=None)
                        .order_by("company_id").values("company_id", "company__name", "role")[:50])
        audit_internal(actor, "account.membership.read", target_type="account", target_id=user_id)
        return output({"items": [{"companyId": str(x["company_id"]), "name": x["company__name"], "role": x["role"]} for x in rows]})


class InternalAccountState(APIView):
    @extend_schema(request=AccountState, operation_id="stage5_control_account_state", responses=SCHEMAS["account"], tags=["Internal control"])
    @transaction.atomic
    def patch(self, request, user_id):
        v = parsed(AccountState, request.data)
        actor = require_internal(request, "account.status", reason=v["reason"])
        target = account_target(user_id, lock=True)
        account_protected(actor, target)
        before = target.is_active
        if before != v["active"]:
            target.is_active = v["active"]
            target.save(update_fields=["is_active"])
        revoked = revoke_account(target) if not target.is_active else 0
        audit_internal(actor, "account.status", target_type="account", target_id=user_id,
                      metadata={"before": before, "after": target.is_active, "revoked": revoked})
        return output(account_json(target, staff=True))


class InternalAccountRevoke(APIView):
    @extend_schema(request=Reason, operation_id="stage5_control_account_revoke", responses=SCHEMAS["revoke"], tags=["Internal control"])
    @transaction.atomic
    def post(self, request, user_id):
        v = parsed(Reason, request.data)
        actor = require_internal(request, "account.revoke", reason=v["reason"])
        target = account_target(user_id, lock=True)
        account_protected(actor, target)
        if target.is_staff and OWNER not in actor.platform_operation_roles:
            raise PermissionDenied("Сессии сотрудников закрывает только владелец платформы.")
        count = revoke_account(target)
        audit_internal(actor, "account.sessions.revoke", target_type="account", target_id=user_id,
                       metadata={"revoked": count})
        return output({"revoked": count})


def change_roles(actor, user_id, roles):
    target = account_target(user_id, lock=True)
    account_protected(actor, target)
    before = platform_roles(target)
    after = set_departments(actor, True, target.pk, roles)
    if set(before) - set(after):
        revoke_account(target)
    audit_internal(actor, "account.departments", target_type="account", target_id=target.pk,
                   metadata={"before": before, "after": after})
    return after


class InternalAccountRoles(APIView):
    @extend_schema(request=Roles, operation_id="stage5_control_account_roles", responses=SCHEMAS["roles"], tags=["Internal control"])
    @transaction.atomic
    def put(self, request, user_id):
        v = parsed(Roles, request.data)
        actor = require_internal(request, "account.roles", reason=v["reason"])
        return output({"roles": change_roles(actor, user_id, v["roles"]), "tenantAccessGranted": False})


class InternalIntegrations(APIView):
    @extend_schema(request=Scope, operation_id="stage5_control_integration_health", responses=SCHEMAS["integrations"], tags=["Internal control"])
    @transaction.atomic
    def post(self, request):
        v = parsed(Scope, request.data)
        actor = require_internal(request, "control.integrations", reason=v["reason"])
        pk = v["companyId"]
        with company_scope(pk):
            company_at(pk)
            rows = list(m.Integration.objects.filter(company_id=pk).order_by("key", "id")
                        .values("key", "status", "errors24h")[:50])
            jobs = list(DeliveryJob.objects.filter(company_id=pk, status__in=("dead", "blocked", "unknown", "retrying"))
                        .values("status").annotate(total=Count("id")).order_by("status"))
        audit_internal(actor, "integration.health.read", target_type="company", target_id=pk)
        return output({"items": rows, "errorCount": sum(x["errors24h"] for x in rows), "queueIssues": jobs, "providerVerified": False})


class InternalAudit(APIView):
    @extend_schema(request=Reason, operation_id="stage5_control_audit_read", responses=SCHEMAS["audit"], tags=["Internal control"])
    @transaction.atomic
    def post(self, request):
        v = parsed(Reason, request.data)
        actor = require_internal(request, "control.audit", reason=v["reason"])
        rows = list(PlatformOperationAudit.objects.order_by("-created_at", "-pk")
                    .values("actor_id", "action", "target_type", "target_id", "outcome", "created_at")[:50])
        audit_internal(actor, "control.audit.read", target_type="platform", target_id="-")
        return output({"items": rows})


class CompanyPlanSnapshot(APIView):
    @extend_schema(request=Reason, operation_id="stage5_control_company_plan_snapshot",
                   responses=SCHEMAS["assignment"], tags=["Internal control"])
    @transaction.atomic
    def post(self, request, company_id):
        from .plans_guard import is_active
        from .plans_models import CompanyPlanAccess

        v = parsed(Reason, request.data)
        actor = require_internal(request, "plans.inspect", reason=v["reason"])
        with company_scope(company_id):
            company_at(company_id)
            record = (CompanyPlanAccess.objects.filter(company_id=company_id).select_related("version__plan")
                      .only("revision", "active", "starts_at", "ends_at", "version__version", "version__plan__code")
                      .first())
            result = {"assigned": record is not None}
            if record:
                result.update(planCode=record.version.plan.code, planVersion=record.version.version,
                              revision=record.revision, active=is_active(record))
        audit_internal(actor, "company.plan_assignment.read", target_type="company", target_id=company_id,
                       metadata={"revision": result.get("revision")})
        return output(result)
