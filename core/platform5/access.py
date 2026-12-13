"""An internal department never grants tenant membership or impersonation."""
from contextlib import contextmanager
import re

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from core.platform_access import platform_roles
from .access_models import PlatformOperationAudit


OWNER = "platform_owner"
CAPABILITIES = {
    "plans.manage": {OWNER},
    "demonstration.manage": {OWNER},
    "demonstration.review": {OWNER},
    "plans.inspect": {OWNER, "finance"},
    "support.queue": {OWNER, "support"},
    "sales.requests": {OWNER, "sales"},
    "support.tickets": {OWNER, "support"},
    "moderation.review": {OWNER, "moderator"},
    "settings.inspect": {OWNER, "engineer"},
    "settings.manage": {OWNER},
    "incidents.inspect": {OWNER, "support", "engineer"},
    "incidents.manage": {OWNER},
    "control.open": {OWNER, "sales", "moderator", "support", "finance", "engineer"},
    "company.directory": {OWNER, "sales", "moderator", "support", "finance"},
    "company.status": {OWNER, "moderator"},
    "company.history": {OWNER, "moderator", "support"},
    "account.directory": {OWNER, "support"},
    "account.memberships": {OWNER, "support"},
    "account.status": {OWNER},
    "account.revoke": {OWNER, "support"},
    "account.roles": {OWNER},
    "control.audit": {OWNER},
    "control.integrations": {OWNER, "engineer"},
    "control.errors": {OWNER, "engineer"},
}
PROCEDURES = {
    "plans.inspect", "support.tickets", "moderation.review", "company.status", "company.history", "account.directory", "account.memberships",
    "account.status", "account.revoke", "account.roles", "control.audit",
    "control.integrations", "control.errors", "incidents.manage", "settings.manage",
}
REASON_PATTERN = re.compile(r"^[A-Za-zА-Яа-яЁё0-9][A-Za-zА-Яа-яЁё0-9 ./_:—-]{7,149}$")


def validate_reason(reason):
    if not isinstance(reason, str) or not REASON_PATTERN.fullmatch(reason.strip()):
        raise ValidationError({"reason": "Укажите основание (8–150 символов) или номер заявки; без секретов/контактов."})
    return reason.strip()


def require_internal(request, capability, *, reason=None, target_type="", target_id="", sensitive=False):
    """Check current DB status, department and MFA; optionally require an operational justification.

    Callers authorize a precise capability and still validate the target and audit
    the allowed outcome inside their action transaction. No implicit owner wildcard.
    """
    from core.models import AccessSession

    user = getattr(request, "user", None)
    auth = getattr(request, "auth", None)
    if not getattr(user, "is_authenticated", False) or not isinstance(auth, AccessSession):
        raise PermissionDenied("Требуется внутренняя сессия с 2FA.")
    users = get_user_model().objects
    # For mutation endpoints, serialize our own role/session management methods
    # with authorization. Nothing is taken from a role claim or browser header.
    if connection.in_atomic_block and request.method not in ("GET", "HEAD", "OPTIONS"):
        users = users.select_for_update()
    actor = users.filter(pk=user.pk, is_active=True, is_staff=True).first()
    if not AccessSession.objects.filter(pk=auth.pk, user_id=user.pk, revoked_at__isnull=True,
                                        expires_at__gt=timezone.now(),
                                        mfa_verified=True).exists():
        raise PermissionDenied("Требуется действующая внутренняя сессия с 2FA.")
    roles = platform_roles(actor) if actor else []
    if not set(roles).intersection(CAPABILITIES.get(capability, ())):
        raise PermissionDenied("Недостаточно прав для внутреннего действия.")
    if sensitive or capability in PROCEDURES:
        actor.platform_operation_reason = validate_reason(reason)
    actor.platform_operation_roles = roles
    return actor


def audit_internal(actor, action, *, target_type, target_id, reason="", outcome="success", metadata=None):
    """Write one operational event; no request data, names, emails, raw logs or credentials.

    Metadata is opt-in and must consist of public enumerated domain states or opaque IDs.
    """
    reason = validate_reason(reason) if reason else getattr(actor, "platform_operation_reason", "")
    return PlatformOperationAudit.objects.create(
        actor=actor, action=action, role_snapshot=getattr(actor, "platform_operation_roles", None) or platform_roles(actor),
        target_type=target_type, target_id=str(target_id), reason=reason, outcome=outcome, metadata=metadata or {},
    )


@contextmanager
def _setting(key, value):
    with transaction.atomic():
        if connection.vendor != "postgresql":
            yield
            return
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_setting(%s, true)", [key])
            previous = cursor.fetchone()[0] or ""
            cursor.execute("SELECT set_config(%s, %s, true)", [key, str(value)])
        try:
            yield
        except BaseException:
            # Exiting the inner atomic savepoint rolls back the changed setting, even
            # if the underlying operation left the SQL transaction aborted.
            raise
        else:
            with connection.cursor() as cursor:
                cursor.execute("SELECT set_config(%s, %s, true)", [key, previous])


@contextmanager
def company_scope(company_id):
    with _setting("app.company_id", company_id):
        yield


@contextmanager
def company_directory():
    # SELECT only, and only Company. Never enable the existing broad admin GUC.
    with _setting("app.platform5_company_directory", "true"):
        yield
