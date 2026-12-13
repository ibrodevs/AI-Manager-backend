"""One tenant-scoped policy shared by history, plan preparation and review."""
from dataclasses import dataclass
import hashlib
import json
from uuid import UUID

from django.db.models import F, Window
from django.db.models.functions import RowNumber

from .. import models as m
from .models_delivery import DeliveryJob
from .sync_exchange import PROVIDERS


TRANSIENT_READ = {"provider_read_failed", "read_transport_failure"}
MANUAL = {"processing", "unknown"}
PUBLIC_STATUS = {
    "awaiting_external", "processing", "unknown", "retry", "cancelled", "conflict",
    "blocked", "failed", "error", "read", "updated", "unchanged",
}
PUBLIC_REASON = TRANSIENT_READ | {
    "no_approved_test_connection", "local_revision_changed", "reviewed_read_only",
    "operator_disconnected", "mapping_removed", "mapping_reviewed", "superseded_plan", "connection_revision_changed",
    "connection_changed_after_read", "mapping_changed_after_read", "write_ack_unknown",
    "write_confirmation_incomplete", "provider_response_invalid", "provider_rate_limit",
    "provider_auth_or_scope", "provider_rejected", "remote_deleted_or_cursor_gone",
    "remote_missing", "remote_version_changed", "remote_resource_mismatch",
    "remote_snapshot_read", "stable_row_snapshot_read", "mapped_crm_resource_read",
    "remote_already_matches", "calendar_patch_acknowledged", "calendar_resource_invalid",
    "calendar_mapping_invalid", "approved_etag_required", "provider_etag_missing",
    "remote_mapping_marker_mismatch", "remote_time_interval_unsupported",
    "calendar_event_outside_private_test_scope", "calendar_time_interval_invalid",
    "spreadsheet_mapping_invalid", "explicit_bounded_sheet_range_required",
    "spreadsheet_response_invalid", "spreadsheet_row_missing_or_ambiguous",
    "crm_resource_invalid", "crm_target_invalid", "crm_revision_unavailable",
    "official_provider_not_authorized", "authorized_transport_required", "write_not_approved",
    "provider_atomic_precondition_unavailable", "prepared_operation_mismatch",
}


def source_payload(entity, row):
    if entity == "appointment":
        return dict(id=str(row.pk), start=row.starts_at.isoformat(), end=row.ends_at.isoformat(), status=row.status)
    return dict(id=str(row.pk), number=row.number, status=row.status)


def fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class Policy:
    latest: object = None
    can_plan: bool = False
    can_review: bool = False
    retry_allowed: bool = False


def _policy(con, mapping, last, source, locked, reviewed, revision):
    if source is None or con.status != "prepared" or locked:
        return Policy(last)
    if not last:
        return Policy(last, True, True)
    fresh = source == mapping.fingerprint
    if last.status == "awaiting_external":
        # An unchanged plan is already pending. Reviewing a stale mapping cancels it.
        return Policy(last, False, not fresh)
    if last.status == "retry" and not reviewed:
        eligible = (last.reason in TRANSIENT_READ and con.provider in PROVIDERS and fresh
                    and last.fingerprint == source and last.expected_remote_version == mapping.remote_version
                    and revision == con.revision and last.finished_at is not None)
        # Non-read failures never turn into retries. A changed source/revision requires
        # a fresh mapping review, which acknowledges it for a separate new plan.
        return Policy(last, False, not eligible, eligible)
    if last.status in {"conflict", "retry", "blocked", "failed", "error"}:
        return Policy(last, reviewed and fresh, True)
    if last.status not in {"cancelled", "read", "updated", "unchanged"}:
        return Policy(last)
    return Policy(last, True, True)


def policies(con, mappings):
    """Latest state per mapping, regardless of the display limit on history. No N+1 reads."""
    rows = con.attempts.filter(company_id=con.company_id, mapping_id__in=[x.pk for x in mappings])
    latest = {x.mapping_id: x for x in rows.annotate(position=Window(
        RowNumber(), partition_by=[F("mapping_id")], order_by=[F("created_at").desc(), F("pk").desc()]
    )).filter(position=1)}
    locked = set(rows.filter(status__in=MANUAL).values_list("mapping_id", flat=True))
    sources = {}
    for entity, model, fields in (
        ("appointment", m.Appointment, ("starts_at", "ends_at", "status")),
        ("lead", m.Lead, ("number", "status")),
    ):
        ids = [x.local_id for x in mappings if x.entity == entity]
        for row in model.objects.filter(company_id=con.company_id, pk__in=ids).only("id", *fields):
            sources[entity, row.pk] = fingerprint(source_payload(entity, row))

    # Bind decisions to immutable attempt IDs, not to a UI flag or a timestamp.
    audit = m.Audit.objects.filter(company_id=con.company_id, entity=con.provider)
    failures = [str(x.pk) for x in latest.values() if x.status in {"retry","conflict","blocked","failed","error"}]
    reviewed = set(audit.filter(action="integration.sync.review", after__reviewOf__in=failures)
                   .values_list("after__reviewOf", flat=True)) if failures else set()
    retries = [str(x.pk) for x in latest.values() if x.status == "retry"]
    revisions = {a["attempt"]: a.get("revision") for a in audit.filter(
        action="integration.sync.plan", after__attempt__in=retries).values_list("after", flat=True)} if retries else {}
    result = {}
    for mapping in mappings:
        last = latest.get(mapping.pk)
        key = str(last.pk) if last else ""
        result[mapping.pk] = _policy(con, mapping, last, sources.get((mapping.entity, mapping.local_id)),
                                     mapping.pk in locked, key in reviewed, revisions.get(key))
    return result


def local_receipts(c, attempts):
    """Only link an actual saved local alert that still belongs to this viewer."""
    keys = {f"notify:integration.error:sync-attempt:{x.pk}": x.pk for x in attempts
            if x.status in {"unknown", "retry", "failed", "error"}}
    if not keys:
        return {}
    jobs = DeliveryJob.objects.filter(company=c.company)
    dispatch = {f"notify:dispatch:{pk}:{c.user.pk}:in_app": keys[key] for pk, key in
                jobs.filter(kind="notification.fanout", idempotency_key__in=keys).values_list("pk", "idempotency_key")}
    refs = {}
    for key, ref in jobs.filter(kind="notification.send", idempotency_key__in=dispatch,
                                status="saved", result_code="in_app_saved").values_list("idempotency_key", "provider_ref"):
        try:
            refs[UUID(ref)] = dispatch[key]
        except ValueError:
            continue
    return {refs[pk]: str(pk) for pk in m.Notification.objects.filter(
        company=c.company, user=c.user, kind="integration.error", pk__in=refs).values_list("pk", flat=True)}


def attempt_row(row, eligible=False, notification=None):
    return dict(id=str(row.pk), eventId=str(row.event_id), mappingId=str(row.mapping_id) if row.mapping_id else None,
                status=row.status if row.status in PUBLIC_STATUS else "unknown",
                reason=row.reason if row.reason in PUBLIC_REASON else "manual_review_required",
                createdAt=row.created_at, finishedAt=row.finished_at, retryAllowed=eligible,
                notificationId=notification, externalDelivery=False)
