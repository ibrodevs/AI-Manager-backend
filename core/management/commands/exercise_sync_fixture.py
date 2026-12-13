"""Advance one fixed Stage 4 synthetic mapping, without any network transport."""
import os
from time import monotonic, sleep
import uuid

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction

from core import models as m
from core.communications.delivery_worker import tick
from core.communications.models_sync import SyncAttempt, SyncMapping
from core.communications.sync import execute_approved_attempt
from core.communications.sync_exchange import Authorization, WireResponse
from core.isolation import runtime_database_issues
from core.middleware import set_tenant
from .seed_communications_fixture import addr, laboratory


def check_database():
    cfg = connection.settings_dict
    name = str(cfg["NAME"])
    if not (
        settings.DEBUG and os.getenv("STAGE4_SYNTHETIC_ONLY") == "1"
        and os.getenv("SYNTHETIC_SYNC_E2E") == "1"
        and not settings.COMMUNICATIONS_OUTBOUND_ENABLED and not settings.ALLOW_OUTBOUND_EMAIL
        and connection.vendor == "postgresql"
        and cfg["HOST"] in {"127.0.0.1", "::1", "localhost"}
        and (name in {"allmanager", "pmfe", "stage3_business"} or name.startswith("allmanager_synthetic_"))
        and not runtime_database_issues(connection)
    ):
        raise CommandError("Requires an isolated Stage 4 loopback PostgreSQL runtime with outbound disabled.")


class Command(BaseCommand):
    help = "Exercise a reviewed read in the local S4_SYNC fixture only. No real provider."

    def add_arguments(self, parser):
        parser.add_argument("--step", choices=("outage", "recover"), required=True)

    def handle(self, *args, step, **options):
        check_database()
        cid = laboratory("SYNC")
        lead_id = uuid.uuid5(uuid.NAMESPACE_DNS, "sync-lead-4.example.invalid")
        outage = step == "outage"
        expected = "retry" if outage else "read"
        final_reason = "provider_read_failed" if outage else "stable_row_snapshot_read"
        with transaction.atomic():
            set_tenant(cid)
            check = m.Membership.objects.filter(company_id=cid, company__name="Stage 4 SYNC Lab")
            leads = m.Lead.objects.filter(company_id=cid)
            if not (check.count() == 1 and check.filter(role="owner", user__username=addr("SYNC")).exists()
                    and leads.count() == 1 and leads.filter(pk=lead_id, number=1, type="other", status="new",
                    title="Синтетическая заявка для сопоставления").exists()):
                raise CommandError("A fresh S4_SYNC owner and lead are required.")
            mapping = SyncMapping.objects.filter(company_id=cid, connection__company_id=cid,
                connection__provider="google_sheets", connection__target="sheet-lab", connection__status="prepared",
                local_id=lead_id, entity="lead", remote_id="test_row_2").first()
            if not mapping:
                raise CommandError("Expected the fixed synthetic sheet mapping.")
            rows = list(SyncAttempt.objects.filter(company_id=cid, connection_id=mapping.connection_id,
                mapping=mapping).order_by("created_at", "pk")[:3])
            if len(rows) != (1 if outage else 2):
                raise CommandError("Expected exactly one plan and, for recovery, one reviewed retry.")
            current = rows[-1]
            if not outage and not (
                (rows[0].status, rows[0].reason) == ("retry", "provider_read_failed")
                and m.Audit.objects.filter(company_id=cid, action="integration.sync.plan",
                    entity="google_sheets", after__attempt=str(current.pk), after__retryOf=str(rows[0].pk)).exists()
            ):
                raise CommandError("Review the latest failed read before recovery.")
            pending = "no_approved_test_connection" if outage else "reviewed_read_only"
            if (current.status, current.reason) not in {("awaiting_external", pending), (expected, final_reason)}:
                raise CommandError("Unexpected fixture state.")

        def fake_wire(request):
            if request.method != "GET" or request.provider != "google_sheets":
                raise CommandError("Only the synthetic read is supported.")
            return WireResponse(503, {}) if outage else WireResponse(200, {"values":[["test_row_2", "1", "new"]]})

        status = execute_approved_attempt(cid, current.pk, authorized_company_id=cid,
            authorization=Authorization("google_sheets", "sheet-lab", True),
            transport=fake_wire, sheets_range="Lab!A2:C2")
        if status != expected or tick(cid)["failed"]:
            raise CommandError("The fixture did not reach the requested result.")
        # In browser CI a separate worker can already hold the fanout lease.
        # Poll only our saved local receipt, never dispatch another sync attempt.
        deadline = monotonic() + 4
        while True:
            with transaction.atomic():
                set_tenant(cid)
                current.refresh_from_db()
                if current.reason != final_reason or leads.count() != 1 or not leads.filter(pk=lead_id, status="new").exists():
                    raise CommandError("Expected the original source and the requested result.")
                count = m.Notification.objects.filter(
                    company_id=cid, user__username=addr("SYNC"), kind="integration.error").count()
            if count == 1:
                break
            if count > 1 or monotonic() >= deadline:
                raise CommandError("Expected one saved local failure notification.")
            sleep(0.1)
        self.stdout.write(f"S4_SYNC {status}; one local notification, no external delivery.")
