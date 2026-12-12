# Stage 5 support

## Client and staff entry points

- `/app/support`: choose a category and priority, describe the issue, optionally attach approved types, and consent to sharing **this specific ticket only** with support. A company administrator/owner can see its company cases; other members see cases they opened. Users receive in-app notifications for staff responses and status changes, not external delivery.
- `/app/support/help`: factual, versioned-in-code articles. `/app/support/status` shows current Django/database/cache response and the age of the last communication-worker heartbeat. External providers are reported as unverified. This is not continuous uptime monitoring, a production SLA, or proof of external communication.
- `/platform/support`: opaque routing queue for the Support department and platform owner in a currently valid MFA session. The queue does not contain ticket subjects, contents, file names, requester details or company names. Enter a short operational purpose to open a specific case; every successful internal content read, attachment download, reply and change writes a platform audit event. Roles and session are rechecked on every request.

The ticket consent confirms only handling the submitted materials. There is **no impersonation route**, no token generated for another person, no general ability to read the client workspace, CRM, calls or uploaded documents, and no cross-tenant administration GUC. Load a ticket under one exact `company_scope` using the opaque locator, then restore the previous scope. Do not work around missing consent or use real customer attachments for testing.

### Attachments and states

PNG and JPEG are validated and re-encoded, removing metadata; UTF-8 TXT is allowed as a private attachment. Maximum 1 MiB per file, three files and 1.5 MiB total per message. Files are downloaded as attachments through a fresh role/tenant/case check; private history and file responses are non-cacheable.

Reply to an open case, assign/reassign a current specialist, or close/reopen. First-response timestamps reflect real stored replies; tariff response targets in v2.4 require approval of support hours/coverage and are not claimed as guaranteed. Existing company/role access and uptime status can change after an earlier successful page load.

The staff queue capability is `support.queue`; reading consented case content or changing it requires `support.tickets` and a reason. Staff reply is limited to the assigned specialist (or platform owner); unassigned work is claimed when the first specialist replies. No external email or Telegram transport is connected for support.

## Verification

Run `python manage.py test core.test_platform5_support` on an isolated PostgreSQL fixture and Chromium `stage5-support.spec.ts` on the matching Django/Next pair with the synthetic client/staff/other roles. Any hosted verification must use explicit synthetic tenants, isolated storage, consent, and disabled outbound providers. Do not treat local tests as production release approval.
