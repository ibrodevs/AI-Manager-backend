"""Additive CSV and plain XLSX imports. A signed preview alone never authorizes a write."""
from datetime import timedelta
from decimal import Decimal
import hmac
import json
from pathlib import PurePath
import re
from types import SimpleNamespace
from unicodedata import normalize
from uuid import uuid5

from cryptography.fernet import InvalidToken
from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from . import business_service_xlsx as xlsx, models as m, services as s
from .auth import cipher
from .business_knowledge_models import ServiceImportJob as Job
from .business_knowledge_worker import StorageUnavailable
from .communications.delivery import Outcome, enqueue, handler, transition
from .communications.models_delivery import DeliveryJob
from .knowledge_extract import MAX_FILE, MAX_TEXT, extract
from .platform5.access import company_scope
from .platform5.plans_guard import ensure_access, PlanDenied

KIND = "knowledge.import_services"
VERSION = "csv-v1"
LIFETIME = timedelta(minutes=15)
MAX_PENDING = 4
# UTF-8 including an optional BOM, still subject to the shared character limit.
MAX_BYTES = min(MAX_FILE, MAX_TEXT * 4 + 3)
MAX_CATALOGUE_SCAN = 10_000


class _ImportExpired(Exception):
    """The deadline elapsed inside the atomic insert; roll every batch back."""


class ImportConflict(APIException):
    status_code = 409
    default_code = "service_import_conflict"
    default_detail = "Данные или параметры изменились. Повторите предпросмотр."


class PreviewExpired(APIException):
    status_code = 410
    default_code = "service_preview_expired"
    default_detail = "Срок предпросмотра истёк. Проверьте таблицу ещё раз."


def private_storage():
    if connection.vendor != "postgresql":
        raise StorageUnavailable()
    with connection.cursor() as cursor:
        cursor.execute("""
            SELECT relrowsecurity AND relforcerowsecurity AND row_security_active(oid)
                   AND NOT pg_has_role(relowner, 'MEMBER')
              FROM pg_class WHERE oid = to_regclass(%s)
        """, [Job._meta.db_table])
        matched = cursor.fetchone()
    if not matched or not matched[0]:
        raise StorageUnavailable()


def author(company_id, actor_id, membership_id, *, lock=False):
    companies = m.Company.objects.filter(pk=company_id, archived_at=None).exclude(status__in=("closed", "suspended"))
    members = m.Membership.objects.select_related("user").filter(
        company_id=company_id, pk=membership_id, user_id=actor_id, user__is_active=True, removed_at=None, disabled_at=None)
    if lock:
        companies, members = companies.select_for_update(), members.select_for_update()
    company, member = companies.first(), members.first()
    if not company or not member or member.branch_ids or member.service_ids:
        raise PermissionDenied("Для импорта нужен доступ ко всему каталогу компании.")
    s.demand(SimpleNamespace(member=member), "kb")
    ensure_access(company.pk)
    return company, member


def own(ctx):
    return Job.objects.filter(company=ctx.company, actor=ctx.user, membership_id=ctx.member.pk).defer("pending_file")


def _name_key(name):
    return " ".join(normalize("NFKC", name).casefold().split())


def _csv_rows(raw):
    try:
        return extract(SimpleUploadedFile("import.csv", raw))["rows"]
    except ValidationError:
        raise ValidationError("Проверьте CSV: UTF-8, до 300 строк данных, 40 столбцов и 40 000 символов.",
                              code="invalid_csv") from None


def parse(raw, columns, version):
    """Exactly the same bounded parser and mapping for preview and worker."""
    rows = xlsx.rows(raw, columns["name"]) if version == xlsx.VERSION else _csv_rows(raw)
    indices = list(columns.values())
    if (len(rows) < 2 or len(set(indices)) != len(indices) or
            any(i >= len(rows[0]) or not rows[0][i].strip() for i in indices)):
        raise ValidationError("Нужны заголовок и разные столбцы для выбранных полей.", code="invalid_mapping")
    parsed, seen = [], set()
    for number, cells in enumerate(rows[1:], 2):
        if not any(cell.strip() for cell in cells):
            continue
        if len(cells) != len(rows[0]):
            raise ValidationError(f"Строка {number}: число столбцов отличается от заголовка.", code="invalid_row")
        name = cells[columns["name"]].strip()
        key = _name_key(name)
        if key in seen:
            raise ValidationError(f"Строка {number}: повтор названия услуги в таблице.", code="duplicate_row")
        if not key or len(name) > 120 or not name.isprintable():
            raise ValidationError(f"Строка {number}: проверьте название услуги.", code="invalid_row")
        seen.add(key)
        raw_price = cells[columns["price"]].strip()
        if not re.fullmatch(r"[0-9]{1,9}([.,][0-9]{1,2})?", raw_price):
            raise ValidationError(f"Строка {number}: нужна точная цена с не более чем двумя знаками после запятой.", code="invalid_row")
        price = int(Decimal(raw_price.replace(",", ".")) * 100)
        if price > 100_000_000 * 100:
            raise ValidationError(f"Строка {number}: цена превышает допустимый предел.", code="invalid_row")
        duration = cells[columns["duration"]].strip() if "duration" in columns else ""
        if duration and (not re.fullmatch(r"[0-9]{1,4}", duration) or not 1 <= int(duration) <= 1440):
            raise ValidationError(f"Строка {number}: укажите длительность от 1 до 1440 минут.", code="invalid_row")
        parsed.append({"row": number, "name": name, "priceMin": price, "durationMin": int(duration) if duration else None})
    if not parsed:
        raise ValidationError("Нет строк для импорта.", code="invalid_csv")
    return parsed


def _conflict(company, items):
    # No unbounded in-memory directory; fail closed rather than checking only
    # the first page or relying on a branch-scoped result.
    names = {_name_key(item["name"]) for item in items}
    existing = m.Service.objects.filter(company=company).order_by().values_list("name", flat=True)
    for index, name in enumerate(existing[:MAX_CATALOGUE_SCAN + 1].iterator(chunk_size=500)):
        if index >= MAX_CATALOGUE_SCAN:
            return "catalogue_limit"
        if _name_key(name) in names:
            return "duplicate_name"
    return ""


def read_file(upload, *, only_xlsx=False):
    suffix = PurePath(upload.name).suffix.lower()
    is_book = suffix == ".xlsx"
    maximum = xlsx.MAX_XLSX if is_book else MAX_BYTES
    if (not is_book and (only_xlsx or suffix != ".csv")) or len(upload.name) > 160 or not 0 < upload.size <= maximum:
        raise ValidationError("Нужен простой XLSX до 1 МиБ." if only_xlsx else
                              "Нужен CSV в UTF-8 до 40 000 символов или простой XLSX до 1 МиБ.", code="unsupported_file")
    raw = upload.read(maximum + 1)
    if len(raw) != upload.size or is_book != raw.startswith(b"PK\x03\x04"):
        raise ValidationError("Проверьте формат файла и расширение.", code="unsupported_file")
    return raw, xlsx.VERSION if is_book else VERSION


def material(ctx, attrs):
    raw, version = read_file(attrs["file"])
    key = uuid5(ctx.company.pk, f"service-import:{ctx.user.pk}:{ctx.member.pk}:{attrs['requestId']}")
    return key, {field: attrs[field] for field in ("name", "price", "duration") if field in attrs}, raw, version


def _tag(key, currency, count, columns, raw, version):
    meta = json.dumps([version, str(key), currency, count, columns], sort_keys=True).encode()
    return salted_hmac("service-import-v1", meta + b"\0" + raw, algorithm="sha256").hexdigest()


def _signer():
    return signing.Signer(salt="service-import-preview-v1")


def preview(ctx, key, columns, raw, version):
    items = parse(raw, columns, version)
    conflict = _conflict(ctx.company, items)
    if conflict == "catalogue_limit":
        raise ImportConflict("Справочник превышает предел проверки импорта.", code="catalogue_limit")
    if conflict:
        raise ImportConflict("Одна из услуг уже существует. Импорт не заменяет записи и цены.", code="duplicate_name")
    currency, count = ctx.company.currency, len(items)
    expires = (timezone.now() + LIFETIME).replace(microsecond=0)
    tag = _tag(key, currency, count, columns, raw, version)
    token = _signer().sign_object([tag, currency, count, int(expires.timestamp())])
    return {"previewToken": token, "expiresAt": expires, "currency": currency, "count": count, "items": items}


def _binding(row):
    return f"services:{row.company_id}:{row.actor_id}:{row.membership_id}:{row.pk}:{row.request_tag}:".encode()


def submit(ctx, key, columns, raw, version, token):
    """Before entry, confirm the active user and lock the catalogue."""
    try:
        tag, currency, count, deadline = _signer().unsign_object(token)
    except (signing.BadSignature, ValueError, TypeError):
        raise ImportConflict() from None
    if not hmac.compare_digest(tag, _tag(key, currency, count, columns, raw, version)):
        raise ImportConflict()
    previous = own(ctx).filter(pk=key).first()
    if previous:
        if not hmac.compare_digest(previous.request_tag, tag):
            raise ImportConflict()
        return previous
    now = timezone.now()
    if now.timestamp() >= deadline:
        raise PreviewExpired()
    if ctx.company.currency != currency:
        raise ImportConflict()
    if Job.objects.filter(company=ctx.company, status="queued").count() >= MAX_PENDING:
        raise ImportConflict("Дождитесь выполнения одной из задач импорта или отмените её.", code="import_limit")
    row = Job(pk=key, company=ctx.company, actor=ctx.user, membership_id=ctx.member.pk, request_tag=tag,
              version=version, currency=currency, row_count=count, expires_at=now + LIFETIME)
    row.pending_file = cipher().encrypt(_binding(row) + json.dumps(columns).encode() + b"\n" + raw)
    row.save(force_insert=True)
    enqueue(ctx.company.pk, KIND, "services:" + str(row.pk), {"importId": str(row.pk)})
    # Only a committed catalogue change emits knowledge.updated.
    s.audit(ctx, "service.import.queued", row.pk, after={"count": count})
    return row


def state(row):
    return "expired" if row.status == "queued" and row.expires_at <= timezone.now() else row.status


def _complete(row, status, code=""):
    row.status, row.error_code = status, code
    row.completed_at, row.pending_file = timezone.now(), None
    row.save(update_fields=["status", "error_code", "completed_at", "pending_file"])


def discard(row, status):
    if row.status != "queued":
        return
    _complete(row, status, status)
    jobs = DeliveryJob.objects.select_for_update().filter(
        company_id=row.company_id, kind=KIND, idempotency_key="services:" + str(row.pk),
        status__in=("queued", "processing", "retrying"))
    for job in jobs:
        transition(job, Outcome.suppressed("import_" + status))


def expire_imports(company_id, now, *, inactive=False):
    rows = Job.objects.select_for_update().defer("pending_file").filter(company_id=company_id, status="queued")
    if not inactive:
        rows = rows.filter(expires_at__lte=now)
    for row in rows:
        discard(row, "cancelled" if inactive else "expired")


def purge_inactive_imports(restrict_company=None):
    inactive = m.Company.objects.filter(Q(archived_at__isnull=False) | Q(status__in=("closed", "suspended")))
    ids = (restrict_company,) if restrict_company else inactive.values_list("pk", flat=True).iterator()
    for company_id in ids:
        with company_scope(company_id):
            if inactive.select_for_update().filter(pk=company_id).exists():
                expire_imports(company_id, timezone.now(), inactive=True)


def _pending(job):
    return Job.objects.filter(company_id=job.company_id, pk=job.payload["importId"], status="queued")


def prepare(job):
    """Local and side-effect free. A cancelled/replaced claim cannot commit."""
    try:
        with company_scope(job.company_id):
            private_storage()
            row = _pending(job).first()
            if not row or state(row) != "queued" or row.version not in (VERSION, xlsx.VERSION):
                return None
            company, _ = author(row.company_id, row.actor_id, row.membership_id)
            if company.currency != row.currency:
                return None
        plain = cipher().decrypt(bytes(row.pending_file), ttl=int(LIFETIME.total_seconds()))
        prefix = _binding(row)
        if not hmac.compare_digest(plain[:len(prefix)], prefix):
            return None
        mapping, raw = plain[len(prefix):].split(b"\n", 1)
        columns = json.loads(mapping)
        tag = _tag(row.pk, row.currency, row.row_count, columns, raw, row.version)
        if not hmac.compare_digest(row.request_tag, tag):
            return None
        items = parse(raw, columns, row.version)
        return items if len(items) == row.row_count else None
    except (PermissionDenied, PlanDenied, StorageUnavailable, InvalidToken, ValidationError, ValueError, TypeError):
        return None


@handler(KIND, prepare=prepare)
def finish(job, items):
    # process_next holds the company and delivery claim locks until transition.
    row = _pending(job).select_for_update().defer("pending_file").first()
    if not row:
        return Outcome.suppressed("import_inactive")
    if state(row) == "expired":
        _complete(row, "expired", "expired")
        return Outcome.suppressed("import_expired")
    try:
        private_storage()
        company, _ = author(row.company_id, row.actor_id, row.membership_id, lock=True)
    except (PermissionDenied, PlanDenied, StorageUnavailable):
        _complete(row, "cancelled", "access_changed")
        return Outcome.suppressed("import_access_changed")
    if company.currency != row.currency:
        reason = "currency_changed"
    elif row.version not in (VERSION, xlsx.VERSION) or not items or len(items) != row.row_count:
        reason = "preview_invalid"
    else:
        reason = _conflict(company, items)
    if reason:
        _complete(row, "failed", reason)
        return Outcome.dead("import_" + reason)
    if state(row) == "expired":
        _complete(row, "expired", "expired")
        return Outcome.suppressed("import_expired")
    try:
        # Even a late constraint failure must roll back every inserted batch.
        with transaction.atomic():
            m.Service.objects.bulk_create([
                m.Service(company=company, name=item["name"], price_type="exact", currency=row.currency,
                          price_min=item["priceMin"], duration_min=item["durationMin"]) for item in items
            ], batch_size=100)
            if state(row) == "expired":
                raise _ImportExpired
    except _ImportExpired:
        _complete(row, "expired", "expired")
        return Outcome.suppressed("import_expired")
    except IntegrityError:
        _complete(row, "failed", "catalogue_conflict")
        return Outcome.dead("import_catalogue_conflict")
    _complete(row, "ready")
    s.audit(s.ServiceContext(company=company, actor_name="service:catalogue-worker"),
            "kb.service.import", row.pk, after={"count": row.row_count})
    return Outcome.saved("services_imported")
