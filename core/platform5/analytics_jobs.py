"""Private report lifecycle: immutable filters, bounded local work, no provider."""
from contextlib import contextmanager
from datetime import timedelta
import hmac
import json
from time import monotonic
from types import SimpleNamespace
from uuid import uuid5

from cryptography.fernet import InvalidToken
from django.db import connection
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from core import models as m, services as s
from core.auth import cipher
from core.communications.delivery import Outcome, enqueue, handler, transition
from core.communications.models_delivery import DeliveryJob
from .access import company_scope
from .analytics import parsed, report
from .analytics_exports import csv_bytes, write_xlsx
from .analytics_models import AnalyticsReportJob as Report, MAX_RESULT
from .plans_guard import ensure_access, PlanDenied

KIND = "analytics.render"
LIFETIME = timedelta(minutes=15)
MAX_PERSONAL = 4
MAX_TENANT = 16
MAX_DIRECTORY = 500
BUILD_SECONDS = 30
ACTIVE = ("queued", "ready")


class ExportConflict(APIException):
    status_code = 409
    default_code = "analytics_export_conflict"
    default_detail = "Запрос уже использован с другими параметрами."


class ExportGone(APIException):
    status_code = 410
    default_code = "analytics_export_gone"
    default_detail = "Файл недоступен. Создайте новый отчёт."


class ExportUnavailable(APIException):
    status_code = 503
    default_code = "analytics_export_unavailable"
    default_detail = "Защищённое хранилище отчётов недоступно."


def require_private_storage():
    if connection.vendor != "postgresql":
        raise ExportUnavailable()
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT relrowsecurity AND relforcerowsecurity AND row_security_active(oid)
                   AND NOT pg_has_role(relowner, 'MEMBER')
              FROM pg_class WHERE oid = to_regclass('core_analyticsreportjob')
        """)
        row = cursor.fetchone()
    if not row or not row[0]:
        raise ExportUnavailable()


def author(company_id, user_id, membership_id, *, lock=False):
    companies = m.Company.objects.filter(pk=company_id, archived_at=None).exclude(status__in=("closed", "suspended"))
    members = m.Membership.objects.filter(
        company_id=company_id, pk=membership_id, user_id=user_id, user__is_active=True,
        disabled_at=None, removed_at=None).select_related("user")
    if lock:
        companies, members = companies.select_for_update(), members.select_for_update()
    company = companies.first()
    member = members.first()
    if not company or not member:
        raise PermissionDenied("Нет доступа к отчёту.")
    # Same base permission as the ordinary tenant export. The report also
    # contains company-level staff rows; a branch filter is NOT an ACL.
    ctx = SimpleNamespace(company=company, user=member.user, member=member)
    s.demand(ctx, "edit_ops")
    if member.branch_ids or member.service_ids:
        raise PermissionDenied("Для фонового отчёта нужны права на всю компанию.")
    ensure_access(company_id)
    return ctx


def own(ctx):
    return Report.objects.filter(company=ctx.company, actor=ctx.user, membership_id=ctx.member.pk)


def _bounded_directory(company):
    for model in (m.Branch, m.Membership):
        if model.objects.filter(company=company).order_by().values("pk")[:MAX_DIRECTORY+1].count() > MAX_DIRECTORY:
            raise ValidationError("Справочник компании превышает предел фонового отчёта.")


def enqueue_report(ctx, params):
    # The HTTP caller already locked the company and revalidated membership.
    file_type = params["fileType"]
    report_id = uuid5(ctx.company.pk, f"analytics1:{ctx.user.pk}:{ctx.member.pk}:{params['requestId']}")
    query = {k: str(params[k]) if params.get(k) else None for k in ("from", "to", "branch", "employee")}
    signature = json.dumps([file_type, query], sort_keys=True)
    tag = salted_hmac("analytics-request-v1", signature, algorithm="sha256").hexdigest()
    previous = own(ctx).defer("sealed_result").filter(pk=report_id).first()
    if previous:
        # Compare the original request, not newly derived defaults: a retry
        # after local midnight must reference the original calendar period.
        if not hmac.compare_digest(previous.request_tag, tag):
            raise ExportConflict()
        return previous
    now = timezone.now()
    active = Report.objects.filter(company=ctx.company, status__in=ACTIVE, expires_at__gt=now)
    if active.filter(actor=ctx.user).count() >= MAX_PERSONAL or active.count() >= MAX_TENANT:
        raise ExportConflict("Достигнут лимит отчётов. Удалите готовый файл или дождитесь истечения срока.")
    _bounded_directory(ctx.company)
    filters, *_, zone, start, end = parsed(ctx, query, now)
    row = Report.objects.create(
        pk=report_id, company=ctx.company, actor=ctx.user, membership_id=ctx.member.pk,
        request_tag=tag, filters=filters, timezone=str(zone), file_type=file_type, expires_at=now + LIFETIME)
    enqueue(ctx.company.pk, KIND, "analytics:" + str(row.pk), {"reportId": str(row.pk)})
    s.audit(ctx, "analytics.export.queued", row.pk, after={"format": file_type, "status": "queued"})
    return row


def state(row):
    return "expired" if row.status in ACTIVE and row.expires_at <= timezone.now() else row.status


def _binding(row):
    return f"report1:{row.company_id}:{row.pk}:{row.actor_id}:{row.membership_id}:{row.file_type}:{row.request_tag}:".encode()


def read_result(row):
    current = state(row)
    if current in ("expired", "cancelled"):
        raise ExportGone()
    if current != "ready":
        raise ExportConflict("Отчёт не готов к скачиванию.")
    try:
        data = cipher().decrypt(bytes(row.sealed_result), ttl=int(LIFETIME.total_seconds()))
    except InvalidToken:
        raise ExportGone() from None
    prefix = _binding(row)
    if not hmac.compare_digest(data[:len(prefix)], prefix) or len(data) - len(prefix) != row.size:
        raise ExportGone()
    return data[len(prefix):]


def _discard(row, status):
    row.status, row.size, row.sealed_result = status, 0, None
    row.save(update_fields=["status", "size", "sealed_result"])


def discard(row, status="cancelled"):
    if row.status not in ACTIVE:
        return
    queued = row.status == "queued"
    _discard(row, status)
    if queued:
        jobs = DeliveryJob.objects.select_for_update().filter(
            company_id=row.company_id, kind=KIND, idempotency_key="analytics:" + str(row.pk),
            status__in=("queued", "processing", "retrying"))
        for job in jobs:
            transition(job, Outcome.suppressed("report_" + status))


def expire_reports(company_id, now, *, inactive=False):
    rows = Report.objects.select_for_update().defer("sealed_result").filter(company_id=company_id, status__in=ACTIVE)
    if not inactive:
        rows = rows.filter(expires_at__lte=now)
    for row in rows:
        discard(row, "cancelled" if inactive else "expired")


def purge_inactive_reports(restrict_company=None):
    # Archived tenants do not enter the ordinary delivery loop. No report
    # generation, notifications or other jobs may be resumed by this pass.
    inactive = m.Company.objects.filter(Q(archived_at__isnull=False) | Q(status__in=("closed", "suspended")))
    ids = (restrict_company,) if restrict_company else inactive.values_list("pk", flat=True).iterator()
    for company_id in ids:
        with company_scope(company_id):
            if inactive.select_for_update().filter(pk=company_id).exists():
                expire_reports(company_id, timezone.now(), inactive=True)


def _pending(job):
    return Report.objects.defer("sealed_result").filter(
        company_id=job.company_id, pk=job.payload["reportId"], status="queued")


@contextmanager
def _read_budget():
    # Each SELECT is bounded, not just the time at which we accept the result.
    # No connection-wide setting; restore any stricter caller limit.
    with connection.cursor() as cursor:
        cursor.execute("SELECT setting::int FROM pg_settings WHERE name='statement_timeout'")
        previous = cursor.fetchone()[0]
        cursor.execute("SELECT set_config('statement_timeout', %s, true)", [str(min(previous or 5000, 5000))])
    yield
    with connection.cursor() as cursor:
        cursor.execute("SELECT set_config('statement_timeout', %s, true)", [str(previous)])


def prepare_report(job):
    # LOCAL_PREPARERS execute without holding company or delivery locks.
    started = monotonic()
    try:
        with company_scope(job.company_id), _read_budget():
            row = _pending(job).first()
            if not row or state(row) != "queued":
                return None
            ctx = author(row.company_id, row.actor_id, row.membership_id)
            _bounded_directory(ctx.company)
            # In-memory only: use the timezone saved at submission, including
            # when the company has subsequently changed its local timezone.
            ctx.company.timezone = row.timezone
            data = report(ctx, row.filters)
            if data["filters"] != row.filters or data["timezone"] != row.timezone:
                return None
        if monotonic() - started >= BUILD_SECONDS:
            return None
        output = csv_bytes(data) if row.file_type == "csv" else write_xlsx(data)
        if len(output) > MAX_RESULT or monotonic() - started >= BUILD_SECONDS:
            return None
        return output
    except (PermissionDenied, PlanDenied, NotFound, ValidationError):
        return None


@handler(KIND, prepare=prepare_report)
def finish_report(job, result):
    row = _pending(job).select_for_update().first()
    if not row:
        return Outcome.suppressed("report_inactive")
    if state(row) == "expired":
        _discard(row, "expired")
        return Outcome.suppressed("report_expired")
    try:
        ctx = author(row.company_id, row.actor_id, row.membership_id, lock=True)
    except (PermissionDenied, PlanDenied):
        _discard(row, "cancelled")
        return Outcome.suppressed("report_access_changed")
    if not result or len(result) > MAX_RESULT:
        _discard(row, "failed")
        return Outcome.dead("report_not_built")
    row.completed_at = timezone.now()
    row.expires_at = row.completed_at + LIFETIME
    row.sealed_result = cipher().encrypt(_binding(row) + result)
    row.size, row.status = len(result), "ready"
    row.save(update_fields=["status", "sealed_result", "size", "completed_at", "expires_at"])
    s.audit(s.ServiceContext(company=ctx.company, actor_name="service:report-worker"),
            "analytics.export.ready", row.pk, after={"format": row.file_type, "size": row.size})
    return Outcome.saved("report_ready")
