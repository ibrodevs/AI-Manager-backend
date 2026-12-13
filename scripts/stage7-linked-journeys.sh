#!/usr/bin/env bash
# Use a disposable local PostgreSQL migrator credential; Django creates its own test_* database.
set -euo pipefail
cd "$(dirname "$0")/.."
: "${DATABASE_URL:?Local synthetic PostgreSQL migrator URL required}"
export ALLOW_OUTBOUND_EMAIL=0 IDENTITY_EMAIL_ENABLED=0 COMMUNICATIONS_OUTBOUND_ENABLED=0
python - <<'PY'
import os
from urllib.parse import urlsplit
db=urlsplit(os.environ["DATABASE_URL"])
if not (db.scheme=="postgresql" and db.hostname in ("127.0.0.1","localhost") and db.port
        and not (db.query or db.fragment)
        and (db.path=="/stage3_business" or db.path.startswith("/allmanager_synthetic_"))):
    raise SystemExit("Dedicated, explicitly named local synthetic PostgreSQL required.")
PY
python manage.py test --noinput -v 2 \
 core.test_stage7_journeys \
 core.test_business_crm.BusinessCRMTests.test_staff_contact_lead_assignment_kanban_history_and_analytics \
 core.test_business_calendar.BusinessCalendarTests.test_create_confirm_move_cancel_audit_and_real_duration \
 core.test_business_clinic.ClinicFlowTests.test_release_priority_fifo_decline_and_expiry_confirm_next \
 core.gateway6.test_business_ops core.gateway6.test_comms_events core.test_stage2_isolation.RestrictedStage2RoleTests \
 core.test_communications_phone.TelephoneTests.test_signed_provider_contract_in_local_request_only
