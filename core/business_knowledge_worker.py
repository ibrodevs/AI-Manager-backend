"""Durable, offline extraction for the knowledge catalogue.

Only a scoped entry ID enters the shared queue. The input is sealed for a
short time on the tenant record, never served by the API, and cleared on
success, expiry, cancellation or failure. No broker, model or network I/O.
"""
import hmac
import json
from datetime import timedelta
from pathlib import PurePath
from types import SimpleNamespace
from uuid import uuid5

from cryptography.fernet import InvalidToken
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from . import models as m, services as s
from .auth import cipher
from .business_knowledge_models import KnowledgeEntry
from .communications.delivery import Outcome, enqueue, handler, transition
from .communications.models_delivery import DeliveryJob
from .knowledge_extract import MAX_FILE, MAX_TEXT, extract
from .platform5.access import company_scope
from .platform5.plans_guard import PlanDenied, ensure_access

FILE_JOB = "knowledge.extract"
FILE_TTL = timedelta(minutes=15)
MAX_PENDING = 4
FORMATS = {"txt", "csv", "pdf", "docx", "xlsx"}


class StorageUnavailable(APIException):
    status_code = 503
    default_code = "knowledge_storage_unavailable"
    default_detail = "Защищённое фоновое хранилище недоступно. Попробуйте позднее."


def _protected_storage():
    if connection.vendor != "postgresql":
        return False
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT relrowsecurity AND relforcerowsecurity AND row_security_active(oid)
                   AND NOT pg_has_role(relowner, 'MEMBER')
              FROM pg_class WHERE oid = to_regclass('core_knowledgeentry')
        """)
        row = cursor.fetchone()
    return bool(row and row[0])


class UploadConflict(APIException):
    status_code = 409
    default_code = "knowledge_upload_conflict"
    default_detail = "Эта операция уже выполнена с другими параметрами."


def _binding(row):
    # A sealed buffer is valid only for the original row and principal.
    return f"kb1:{row.company_id}:{row.pk}:{row.actor_id}:{row.kind}:{row.source_kind}:".encode("ascii")


def _active_company(company_id):
    return m.Company.objects.filter(pk=company_id, archived_at=None).exclude(
        status__in=("closed", "suspended")).first()


def _allowed(row, *, lock=False):
    if not row.actor_id or not _active_company(row.company_id):
        return False
    members = m.Membership.objects.filter(
        company_id=row.company_id, user_id=row.actor_id, user__is_active=True,
        disabled_at=None, removed_at=None, role__in=("owner", "admin"))
    member = (members.select_for_update() if lock else members).first()
    if not member:
        return False
    try:
        s.demand(SimpleNamespace(member=member), "kb")
        ensure_access(row.company_id)
    except (PermissionDenied, PlanDenied):
        return False
    return True


def submit(ctx, attrs):
    """Called in the existing POST transaction; never extract in the request."""
    from .business_knowledge import MAX_ENTRIES, mask_contacts

    upload = attrs.pop("file")
    request_id = attrs.pop("requestId", None)
    if not request_id:
        raise ValidationError({"requestId": "Для фоновой загрузки нужен UUID операции."})
    if not _protected_storage():
        raise StorageUnavailable()
    name = PurePath(str(upload.name)).name
    fmt = name.rsplit(".", 1)[-1].lower()
    if len(name) > 160 or not 0 < upload.size <= MAX_FILE or fmt not in FORMATS:
        raise ValidationError("Поддерживаются PDF, DOCX, TXT, CSV и XLSX до 2 МиБ.")
    raw = upload.read(MAX_FILE + 1)
    if len(raw) != upload.size:
        raise ValidationError("Не удалось прочитать файл целиком.")
    company = m.Company.objects.select_for_update().get(pk=ctx.company.pk)
    entry_id = uuid5(company.pk, f"kb1:{ctx.user.pk}:{request_id}")
    # Keyed, tenant-specific equality check for replays. No file names,
    # content, user IDs or clear request parameters in queue metadata.
    metadata = json.dumps([str(entry_id), name, attrs], sort_keys=True).encode()
    tag = salted_hmac("kb-upload-v1", metadata + b"\0" + raw, algorithm="sha256").hexdigest()
    key = f"kb-file:{entry_id}:{tag}"
    existing = KnowledgeEntry.objects.defer("pending_file").filter(company=company, pk=entry_id).first()
    if existing:
        if existing.deleted_at or existing.archived_at:
            raise NotFound()
        if not DeliveryJob.objects.filter(company=company, kind=FILE_JOB, idempotency_key=key).exists():
            raise UploadConflict()
        return existing
    entries = KnowledgeEntry.objects.filter(company=company, deleted_at=None)
    if entries.count() >= MAX_ENTRIES:
        raise ValidationError("Не более 300 записей базы знаний.")
    if entries.filter(status="queued").count() >= MAX_PENDING:
        raise UploadConflict("Дождитесь обработки загруженных файлов или отмените одну из задач.")
    title = attrs.get("title") or mask_contacts(name)
    if attrs["kind"] == "dialogue":
        title = mask_contacts(title)
    row = KnowledgeEntry(
        pk=entry_id, company=company, actor=ctx.user, kind=attrs["kind"], title=title[:160],
        category=attrs.get("category", ""), source_kind=fmt, source_name=mask_contacts(name)[:160],
        status="queued", pending_until=timezone.now() + FILE_TTL,
    )
    if not _allowed(row, lock=True):
        raise PermissionDenied("Нет доступа к базе знаний.")
    row.pending_file = cipher().encrypt(_binding(row) + raw)
    row.save(force_insert=True)
    enqueue(company.pk, FILE_JOB, key, {"entryId": str(row.pk)})
    s.audit(ctx, "kb.file.queued", row.pk, after={"status": "queued"})
    return row


def _clear(row, status, body=""):
    row.pending_file = row.pending_until = None
    row.body, row.status, row.assistant_allowed = body, status, False
    row.save(update_fields=["pending_file", "pending_until", "body", "status", "assistant_allowed", "updated_at"])


def cancel_upload(row, *, status="cancelled"):
    """Caller already owns the company lock, as does the worker's final phase."""
    if row.status != "queued":
        return
    _clear(row, status)
    jobs = DeliveryJob.objects.select_for_update().filter(
        company_id=row.company_id, kind=FILE_JOB, payload__entryId=str(row.pk),
        status__in=("queued", "processing", "retrying"))
    for job in jobs:
        transition(job, Outcome.suppressed(f"file_{status}"))


def expire_uploads(company_id, now, *, inactive=False):
    """Only erase overdue or disabled inputs. Never parse while cleaning up."""
    rows = KnowledgeEntry.objects.select_for_update().defer("pending_file").filter(
        company_id=company_id, status="queued")
    if not inactive:
        rows = rows.filter(pending_until__lte=now)
    for row in rows:
        cancel_upload(row, status="cancelled" if inactive else "expired")


def purge_inactive_uploads(restrict_company=None):
    # The normal scheduler intentionally skips archived/closed companies.
    # Only remove pending inputs here; never resume that company's other jobs.
    inactive = m.Company.objects.filter(Q(archived_at__isnull=False) | Q(status__in=("closed", "suspended")))
    tenants = (restrict_company,) if restrict_company else inactive.values_list("pk", flat=True).iterator()
    for company_id in tenants:
        with company_scope(company_id):
            if inactive.select_for_update().filter(pk=company_id).exists():
                expire_uploads(company_id, timezone.now(), inactive=True)


def _pending(job):
    return KnowledgeEntry.objects.filter(
        pk=job.payload["entryId"], company_id=job.company_id, status="queued", kind__in=("document", "dialogue"),
        deleted_at=None, archived_at=None)


def _expired(row):
    return not row.pending_until or row.pending_until <= timezone.now()


def prepare_upload(job):
    """Snapshot and verify briefly, then parse without holding a company lock."""
    from .business_knowledge import mask_contacts

    with company_scope(job.company_id):
        row = _pending(job).first()
        if not row or _expired(row) or not _allowed(row):
            return None
    try:
        plain = cipher().decrypt(bytes(row.pending_file), ttl=int(FILE_TTL.total_seconds()))
        prefix = _binding(row)
        if not hmac.compare_digest(plain[:len(prefix)], prefix):
            return None
        source = SimpleUploadedFile("document." + row.source_kind, plain[len(prefix):])
        text = extract(source)["text"]
        if "\x00" in text:
            return None
        if row.kind == "dialogue":
            text = mask_contacts(text)
        return text if len(text) <= MAX_TEXT else None
    except (InvalidToken, ValidationError, OSError, ValueError, TypeError, RuntimeError):
        # No raw exception body, file name, parser text or provider details.
        return None


@handler(FILE_JOB, prepare=prepare_upload)
def finish_upload(job, result):
    """Claim, entry and rights are checked again before committing any text."""
    row = _pending(job).select_for_update().defer("pending_file").first()
    if not row:
        return Outcome.suppressed("file_inactive")
    if _expired(row):
        status, outcome = "expired", Outcome.suppressed("file_expired")
    elif not _allowed(row, lock=True):
        status, outcome = "cancelled", Outcome.suppressed("file_inactive")
    elif not result:
        status, outcome = "failed", Outcome.dead("file_unreadable")
    else:
        status, outcome = "ready", Outcome.saved("file_ready")
    _clear(row, status, result if status == "ready" else "")
    s.audit(s.ServiceContext(company=row.company, actor_name="service:knowledge-worker"),
            "kb.file." + status, row.pk, before={"status": "queued"}, after={"status": status})
    return outcome
