# Business workflows: acceptance and rollout

This candidate builds on the stage-2 pair. It does not authorize a production deployment.
The dedicated branches cover five groups under `/api/v1/business/`: onboarding, knowledge,
CRM, calendar and clinic. Start in the ordinary app: company settings → onboarding,
Knowledge → library, Contacts/Leads, Calendar, and Calendar → Clinic. Existing operational data
is used; the knowledge read API only exposes a permitted version already published by the owner.

## Schema, role, upgrade and rollback
Apply additive migrations 0023 and 0024 with the migration identity, not the ordinary
application role. Eighteen new tenant tables acquire ENABLE and FORCE ROW LEVEL SECURITY in the
same atomic migration. Existing operational records and stable IDs are not removed by upgrade.
The optional service knowledge fields default to an empty object. The release app must use a
non-owning role without SUPERUSER/BYPASSRLS/CREATEROLE. Apply the existing data/sequence grants
and run `manage.py check_runtime_db` as that role. Set `REQUIRE_RESTRICTED_RUNTIME_DB=1`.
Use a distinct SQL cache table/environment or isolated Redis; for SQL cache run
`manage.py createcachetable` with the release settings and confirm actual runtime read/write.
Never connect this test candidate to the old staging database or production.

For a fresh isolated test installation, `manage.py seed_business_fixture` requires the explicit
`STAGE3_SYNTHETIC_ONLY=1` guard and secrets provided privately for reserved synthetic identities.
It never resets existing users. Two independent owners require TOTP, not a demo login shortcut.
Local CI uses a separate previous-stage demo seed solely for regression coverage. Staging uses
no demo shortcut, no AI key, no payment credentials, and real email/SMS/phone adapters disabled.
No stored diagnosis, triage result or medical record is needed or supported by clinic workflows.

The release test of one indivisible calendar slot runs only on loopback against a named
disposable PostgreSQL database and creates ordinary booking requests. A full pass means exactly one
persisted appointment, one HTTP 201, 49 business conflicts, zero timeouts or other responses, and an
independently verified restricted PostgreSQL runtime LOGIN. There is no public load test.
Clinic events and offers are internal. Do not present an internal/test event as delivered.
A deployment needs an operational scheduler for timeouts even though ordinary clinic reads also
reconcile expired offers. No text message, email or call is required for the synthetic scenario.

Use a separate empty database for staged acceptance. Keep the previous deployment pair, its matching
database and private settings together until acceptance. Do not roll schema migrations backwards in a
database with writes to the new modules. A real cutover requires verified source versions, a fresh
appropriate backup and restore rehearsal, explicit release approval and a procedure to preserve any
post-cutover writes.
