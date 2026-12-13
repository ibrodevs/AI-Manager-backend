"""Canonical business rules for synthetic demonstrations. No provider is constructed."""
from contextlib import contextmanager
from datetime import timedelta
import hashlib
import hmac
import ipaddress
import json
import re
import secrets
from urllib.parse import urlsplit
from uuid import uuid4

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from core import models as core_models, services
from core.business_knowledge import NA_KEY, ctx_for, validate_field
from core.platform5.access import _setting
from .models import DemoQuota, DemoSession, DemoTemplate, DemoTransfer

TOKEN = r"[A-Za-z0-9_-]{43}"
CODE = r"[A-Za-z0-9_-]{32}"
MAX_ACTIONS = 32
SESSION_SETTINGS = {"token_digest": "app.demo_session", "code_digest": "app.demo_code",
                    "result_digest": "app.demo_result"}
ACTIONS = {
    "switch_role": "Сменён учебный шаблон.",
    "create_lead": "Создана учебная заявка.",
    "create_booking": "Создана учебная запись.",
    "finish": "Демосессия завершена.",
    "approve_result_link": "Ссылка подготовлена. Сообщение не отправлялось.",
    "revoke_result_link": "Доступ по ссылке отозван.",
    "revoke": "Демосессия закрыта.",
}
TRANSFER_FIELDS = {"brandName": "company.name", "businessDescription": "company.description"}


def digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


def fail(status, code, detail):
    exc = APIException(detail)
    exc.status_code = status
    exc.demo_code = code
    raise exc


def enabled():
    if not settings.DEMONSTRATION_ENABLED:
        fail(404, "demo_disabled", "Веб-демо отключено.")


def unavailable():
    fail(404, "demo_session_unavailable", "Демосессия недоступна или истекла.")


def template_dict(template):
    return {"slug": template.pk, "version": template.version, **template.content}


def template_for(slug, *, lock=False):
    qs = DemoTemplate.objects.select_for_update() if lock else DemoTemplate.objects
    value = qs.filter(pk=slug).first()
    if not value:
        fail(404, "demo_template_unavailable", "Учебный шаблон недоступен.")
    return value


def source_origin(value):
    """Never resolve DNS, fetch the URL, retain credentials, path, query or fragment."""
    if not isinstance(value, str) or not value or re.search(r"[\\\s\x00-\x1f\x7f]", value):
        raise ValidationError({"sourceUrl": "Укажите HTTPS-адрес публичного сайта без контактов."})
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or url.username is not None or url.password is not None or
                url.port not in (None, 443) or url.path not in ("", "/") or url.query or url.fragment):
            raise ValueError()
        host = (url.hostname or "").rstrip(".").encode("idna").decode("ascii").lower()
        labels = host.split(".")
        if len(labels) < 2 or len(host) > 240 or not re.fullmatch(r"[a-z][a-z0-9-]*", labels[-1]):
            raise ValueError()
        if not all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label) for label in labels):
            raise ValueError()
        if labels[-1] in {"localhost", "local", "internal", "lan", "home", "onion"}:
            raise ValueError()
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError()
        if settings.DEMONSTRATION_SYNTHETIC_ONLY and not (
            host in {"example.com", "example.net", "example.org"} or labels[-1] in {"example", "invalid", "test"}
        ):
            raise ValueError()
    except (ValueError, UnicodeError):
        raise ValidationError({"sourceUrl": "Укажите разрешённый HTTPS-домен без пути или параметров."}) from None
    return "https://" + host


@contextmanager
def scoped_session(secret, *, field="token_digest", mutate=False):
    pattern = CODE if field == "code_digest" else TOKEN
    if not isinstance(secret, str) or not re.fullmatch(pattern, secret):
        unavailable()
    value = digest(secret)
    with _setting(SESSION_SETTINGS[field], value):
        qs = DemoSession.objects.select_for_update() if mutate else DemoSession.objects
        session = qs.filter(**{field: value}).first()
        now = timezone.now()  # Compare after acquiring the row lock, not before waiting for it.
        if not session or session.expires_at <= now or session.state == "revoked":
            unavailable()
        yield session, now


def public_view(row, *, hide_source=False):
    return {
        "id": str(row.pk), "mode": row.mode, "role": row.role, "template": row.template,
        "createdAt": row.created_at, "expiresAt": row.expires_at, "state": row.state,
        "history": row.history, "lead": row.lead, "booking": row.booking,
        "resultLinkStatus": row.result_status, "sourceUrl": None if hide_source else row.source_origin or None,
        "reviewStatus": "not_requested" if hide_source else row.review_status,
    }


def note(row, action, now):
    row.history = [*row.history, {"action": action, "at": now.isoformat(), "label": ACTIONS[action]}][-MAX_ACTIONS:]


def quota(now):
    if connection.vendor != "postgresql" and not settings.DEBUG:
        fail(503, "demo_storage_unavailable", "Для веб-демо требуется PostgreSQL.")
    hour = now.replace(minute=0, second=0, microsecond=0)
    # The singleton hour row plus uniqueness serializes creation across app instances using the same DB.
    row, _ = DemoQuota.objects.select_for_update().get_or_create(window=hour)
    if row.created >= settings.DEMONSTRATION_HOURLY_LIMIT:
        fail(429, "demo_quota_exceeded", "Лимит демосессий на этот час достигнут.")
    row.created += 1
    row.save(update_fields=["created"])


def start(attrs, *, prior_token=None):
    enabled()
    selected = template_dict(template_for(attrs["role"]))
    own = attrs["mode"] == "your_business"
    origin = source_origin(attrs.get("sourceUrl")) if own else ""
    token = secrets.token_urlsafe(32)
    code = secrets.token_urlsafe(24) if own else None
    with transaction.atomic():
        now = timezone.now()
        quota(now)  # Rolls back if the existing browser session or insert is rejected.
        if isinstance(prior_token, str) and re.fullmatch(TOKEN, prior_token):
            with _setting("app.demo_session", digest(prior_token)):
                if DemoSession.objects.filter(token_digest=digest(prior_token), expires_at__gt=now, state="active").exists():
                    fail(409, "demo_session_active", "Сначала завершите текущую демосессию.")
        token_hash = digest(token)
        with _setting("app.demo_session", token_hash):
            row = DemoSession.objects.create(token_digest=token_hash, code_digest=digest(code) if code else None,
                mode=attrs["mode"], role=attrs["role"], template=selected, created_at=now,
                expires_at=now + timedelta(minutes=settings.DEMONSTRATION_TTL_MINUTES),
                source_origin=origin, source_authorized_at=now if own else None,
                review_status="pending" if own else "not_requested")
    snapshot = public_view(row)
    if code:
        snapshot["accessCode"] = code
    return {"token": token, "session": snapshot}


def result_token(secret, request_id):
    # Deterministic for an idempotent retry at the current consent revision, never stored in plaintext.
    key = settings.SECRET_KEY.encode()
    from base64 import urlsafe_b64encode
    return urlsafe_b64encode(hmac.digest(key, f"demo-result/v1:{secret}:{request_id}".encode(), "sha256")).decode().rstrip("=")


def action(token, attrs):
    enabled()
    name = attrs["action"]
    request_id = str(attrs["requestId"])
    signature = digest(json.dumps({k: v for k, v in attrs.items() if k != "requestId"},
                                  ensure_ascii=True, sort_keys=True, separators=(",", ":")))
    with scoped_session(token, mutate=True) as (row, now):
        old = row.requests.get(request_id)
        if old:
            if old != signature:
                fail(409, "demo_request_conflict", "Ключ повторного запроса уже использован.")
            output = {"session": public_view(row), "replayed": True}
            if name == "approve_result_link":
                candidate = result_token(token, request_id)
                if digest(candidate) == row.result_digest:
                    output["resultToken"] = candidate
            return output
        # Also bound record growth. Privacy-related transitions remain possible when the limit is reached.
        if len(row.requests) >= MAX_ACTIONS and name not in {"finish", "revoke_result_link", "revoke"}:
            fail(429, "demo_action_limit", "Лимит действий демосессии исчерпан.")
        if row.state != "active" and name not in {"approve_result_link", "revoke", "revoke_result_link"}:
            fail(409, "demo_finished", "Эта демосессия уже завершена.")
        extra = {}
        if name == "switch_role":
            selected = template_dict(template_for(attrs["role"]))
            row.role, row.template = selected["slug"], selected
            # Existing artifacts stay labeled with the original template; cannot create a second one.
        elif name == "create_lead":
            if row.lead:
                fail(409, "demo_lead_exists", "Учебная заявка уже создана.")
            row.lead = {"id": str(uuid4()), "role": row.role}
        elif name == "create_booking":
            if row.booking:
                fail(409, "demo_booking_exists", "Учебная запись уже создана.")
            slot = next((x for x in row.template["slots"] if x["id"] == attrs["slotId"]), None)
            if not slot:
                raise ValidationError({"slotId": "Выберите слот этого учебного шаблона."})
            row.booking = {"id": str(uuid4()), "slotId": slot["id"], "label": slot["label"], "role": row.role}
        elif name == "finish":
            row.state = "finished"
        elif name == "approve_result_link":
            if row.state != "finished":
                fail(409, "demo_not_finished", "Сначала завершите демосессию.")
            candidate = result_token(token, request_id)
            row.result_digest = digest(candidate)
            row.result_status = "prepared_only"
            row.result_consent_at = now
            extra["resultToken"] = candidate
        elif name == "revoke_result_link":
            if row.result_status != "prepared_only":
                fail(409, "demo_result_unavailable", "Активная ссылка отсутствует.")
            row.result_digest, row.result_status, row.result_consent_at = None, "revoked", None
        elif name == "revoke":
            row.state = "revoked"
            row.result_digest, row.result_status, row.result_consent_at = None, "revoked", None
        if len(row.requests) < MAX_ACTIONS:
            row.requests = {**row.requests, request_id: signature}
        note(row, name, now)
        row.save(update_fields=["role", "template", "state", "result_digest", "result_status",
                                "result_consent_at", "lead", "booking", "history", "requests"])
        return {"session": public_view(row), "replayed": False, **extra}


def read_result(secret, *, shared=False):
    enabled()
    with scoped_session(secret, field="result_digest" if shared else "token_digest") as (row, _):
        if row.state != "finished" or row.result_status != "prepared_only" or not row.result_consent_at:
            unavailable()
        return {"session": public_view(row, hide_source=shared)}


def review_view(row):
    return {"mode": row.mode, "sourceUrl": row.source_origin, "reviewStatus": row.review_status,
            "version": row.review_version, "fields": row.review_fields, "expiresAt": row.expires_at}


def owner_context(request):
    if not request.headers.get("X-Company-ID"):
        raise PermissionDenied("Явно выберите свою компанию.")
    ctx = ctx_for(request, edit=True)
    now = timezone.now()
    context = core_models.AccessSession.objects.select_for_update().filter(pk=request.auth.pk, user=request.user,
        revoked_at__isnull=True, expires_at__gt=now, mfa_verified=True, mfa_verified_at__gt=now-timedelta(minutes=10))
    company = core_models.Company.objects.select_for_update().filter(pk=ctx.company.pk, archived_at__isnull=True).exclude(
        status__in=("suspended", "closed")).first()
    membership = core_models.Membership.objects.select_for_update().filter(pk=ctx.member.pk, company_id=ctx.company.pk,
        user=request.user, role="owner", disabled_at__isnull=True, removed_at__isnull=True)
    if not company or not context.first() or not membership.first():
        raise PermissionDenied("Требуются права владельца и свежая двухфакторная сессия.")
    return ctx


def transfer(request, attrs, *, preview=False):
    enabled()
    with transaction.atomic():
        # Lock account/company/membership and re-read the same demo code on every mutation.
        ctx = owner_context(request)
        if not preview and attrs["expectedCompanyId"] != ctx.company.pk:
            fail(409, "demo_transfer_company_changed", "Выбранная компания изменилась. Повторите предварительный просмотр.")
        with scoped_session(attrs["code"], field="code_digest", mutate=not preview) as (row, now):
            same = DemoTransfer.objects.filter(company_id=ctx.company.pk, demo_id=row.pk).first()
            if same:
                return {"status": "already_transferred", "importedFields": same.imported_fields,
                        "skippedFields": same.skipped_fields, "targetCompanyName": ctx.company.name,
                        "reviewStatus": "approved", "fields": {}, "targetCompanyId": str(ctx.company.pk),
                        "version": row.review_version}
            if row.transferred_at or row.mode != "your_business" or row.review_status != "approved" or not row.review_fields:
                unavailable()
            if not preview and attrs["expectedVersion"] != row.review_version:
                fail(409, "demo_review_changed", "Проверенные сведения обновились. Повторите предварительный просмотр.")
            values = {TRANSFER_FIELDS[k]: v for k, v in row.review_fields.items() if k in TRANSFER_FIELDS}
            # A preview must not create a questionnaire on an empty company.
            questionnaires = core_models.Questionnaire.objects.filter(company_id=ctx.company.pk)
            q = questionnaires.filter(status="draft").first()
            # services.draft() clones the last version's fields if there is no draft yet.
            source = q if q is not None else questionnaires.order_by("-version").first()
            raw = source.fields if source else {}
            na = raw.get(NA_KEY, {})
            if not isinstance(na, dict):
                na = {}
            skipped = [key for key in values if raw.get(key) not in (None, "", []) or key in na]
            imported = {key: validate_field(key, value) for key, value in values.items() if key not in skipped}
            result = {"importedFields": list(imported), "skippedFields": skipped,
                      "targetCompanyName": ctx.company.name, "targetCompanyId": str(ctx.company.pk),
                      "reviewStatus": "approved", "version": row.review_version}
            if preview:
                return {**result, "status": "preview", "fields": imported}
            if set(attrs["expectedFields"]) != set(imported):
                fail(409, "demo_transfer_preview_changed", "Анкета изменилась. Повторите предварительный просмотр.")
            if not imported:
                # No state changes and no code consumption when there is nothing to copy.
                return {**result, "status": "no_changes", "fields": {}}
            q = q or services.draft(ctx.company)
            q.fields = {**q.fields, **imported}
            q.save(update_fields=["fields"])
            DemoTransfer.objects.create(company_id=ctx.company.pk, demo_id=row.pk,
                imported_fields=list(imported), skipped_fields=skipped)
            row.transferred_at = now
            row.save(update_fields=["transferred_at"])
            services.audit(ctx, "kb.demo.import", "questionnaire", after={"fields": sorted(imported)})
            return {**result, "status": "transferred", "fields": {}}
