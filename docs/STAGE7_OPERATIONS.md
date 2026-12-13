# Stage 7: operational acceptance of a private synthetic instance

This profile does **not** change deployed services, does not require a provider, and
does not imply production readiness. Start from the two SHA recorded in the
release report. Save the current service/database/worker versions before any
switch. This profile has persistent volumes but it is not a claim that anyone
has paid for, owns or is operating a permanent hosted environment.

For a one-host Linux installation with verified private TLS, Next.js, paired
release checks and minute sampling, see [private review setup](STAGE7_PRIVATE_REVIEW.md).

## Launch in a dedicated host/account

1. Checkout the backend candidate at its exact SHA. Use a new host or dedicated
   rootless Docker project with Compose v2. Keep the previous DB and services
   untouched. Never restore a production dump here. Store Compose's environment
   file **outside** the checkout/build context, on a private filesystem with
   mode 0600. Use `deploy/stage7/staging.env.example` only as a template; generate
   four independent DB passwords and the Django key, e.g. with `openssl rand -hex 32`.
   Pin approved image digests in the operator's inventory before long-term use;
   verify [PostgreSQL images](https://hub.docker.com/_/postgres) and
   [Redis images](https://hub.docker.com/_/redis), Docker availability, availability zone, resource
   limits and backups before commissioning it.
2. From backend root, set `STAGE7_ENV` to the private path, then:

   ```sh
   export STAGE7_BACKEND_COMMIT="$(git rev-parse HEAD)"  # compare with the approved backend SHA first
   docker compose --env-file "$STAGE7_ENV" -f deploy/stage7/compose.yaml config --quiet
   docker compose --env-file "$STAGE7_ENV" -f deploy/stage7/compose.yaml up -d --build
   curl --fail http://127.0.0.1:8007/health/
   curl --fail http://127.0.0.1:8007/ready/
   docker compose --env-file "$STAGE7_ENV" -f deploy/stage7/compose.yaml ps
   docker compose --env-file "$STAGE7_ENV" -f deploy/stage7/compose.yaml exec -T api python manage.py check_runtime_db
   ```

   Migrations run once with `allmanager_migrator` and complete before API and
   worker start. The API uses `allmanager_runtime`; the scheduler uses
   `allmanager_worker` and refuses a different role or unsafe RLS. Neither
   service receives the bootstrap/migration password. Reuse of an old volume
   skips first Postgres init: prepare an agreed role migration/rotation
   procedure instead of expecting env edits to change existing credentials.
3. Run the exact Next.js candidate behind TLS on the same host or an approved
   private transport to this API. Only the non-root fixed HAProxy gateway
   joins both bridges and binds the published port to host loopback;
   Django, PostgreSQL, Redis, scheduler and workers stay on the internal-only
   bridge without published ports or an external route. This loopback HTTP hop
   must stay private behind a separately approved TLS ingress.
   For a production-mode Next.js BFF, set `DJANGO_API_URL` to the
   TLS-protected internal ingress (for example,
   `https://api-private.example.invalid/api/v1` with a certificate trusted by
   private frontend processes). This is required by the release-status guard.
   Direct loopback HTTP to port 8007 is only for isolated development and
   backend-only CI that explicitly does not claim frontend pin verification.
   Set the same exact frontend HTTPS origin on both apps,
   set `RELEASE_COMMIT_SHA` to the exact verified **frontend** Git SHA,
   `EXPECTED_BACKEND_COMMIT` to the independently approved **backend** SHA,
   `REQUIRE_RELEASE_IDENTITY=1`, use `DATA_SOURCE=django`, turn mock auth and indexing off, and restrict access
   to authorized people via the staging ingress. Do not connect the stage 7
   synthetic features to working tenant IDs, payments, provider credentials or
   any externally deliverable address. Keep real registration delivery disabled;
   seed **synthetic** contacts/roles via the documented stage commands or restore
   a verified synthetic archive and run forward migrations as needed.

## Service policy and instrumentation

- PostgreSQL has persistent volumes, RLS and a non-owner runtime; `/ready/`
  confirms a database/cache round-trip and (with the flag) RLS configuration.
  `/health/` only confirms the process. No transport, scheduler, hosted expiry,
  access ownership, backup or provider claim can be inferred from either HTTP
  status. Document actual deployment SHA/key versions/region, volume owners,
  maintenance/expiry and the operator before acceptance.
- Redis is attached only to the private internal network, no published port
  and no external traffic. Its AOF survives restart; it is shared throttling
  cache, not the durable job store and not the sole copy of any business result.
  Compose selects Redis 7.4.12; the local direct process proof used 7.4.7.
  Re-run the cache and worker probes on the actual selected image before acceptance.
  Any hosted stage that uses PostgreSQL `allmanager_cache` instead must explicitly
  document and agree the narrower shared-cache substitute; create it as
  migrator, grant runtime access, test rate limits, and do not claim Redis
  or Celery were tested there. Avoid publicly accessible Redis; use verified TLS
  and dedicated auth if Redis is in any separate network.
- A single durable worker runs `run_communications_worker --interval 2` as
  **the** communications/clinic scheduler. Timers do not depend on web traffic.
  The loop advances due tickets, waitlist timers, call leases, notification
  fanout and gateway events using the same business methods. Do not add
  legacy Celery beat's overlapping clinic/voice schedules. The older
  `core_outbox` email queue is **not** drained by this process; the monitor
  reports due legacy email and not-configured legacy email separately. Old
  `lead_created` outbox entries are informational records without an email
  handler; count them as `legacyNonDeliverable`, not as a delivery alert. Actual legacy SMTP sending
  requires a separate approved SMTP runner/reconciliation and tests. There is
  no external send in this profile. Expected local `blocked` work is counted
  but not a provider success; track changes to `blocked`, investigate unknown
  results and do not blindly replay them. Treat worker heartbeat and business
  time-to-offer as separate indicators. A non-overlapping `retention` service
  runs `cleanup_demonstration` on startup and hourly under the separate worker
  credential; errors exit nonzero for supervision, and logs contain only purge
  counts. The retention health check requires a successful cleanup marker
  within two hours (no future timestamps); alert on unhealthy or missing service.
  Do not use a cleanup run to infer deletion in an older or hosted environment; verify against its own data.
- CRM attachments, support files, logos and **synthetic audio bytes** stay
  in protected PostgreSQL, accessible via existing authorized Django routes
  rather than a public media volume. This is a restricted staging storage
  choice, not acceptance of production files or provider recording storage.
  TLS ingress, encrypted disks/backups, quotas, permissions, recovery, retention
  and role revocation are explicit acceptance gates. S3/Seaweed/SIP/provider
  recording paths are disabled; decide on a private bucket/credentials,
  network and retention before any approval to enable them.
- Run the private monitor on the host every minute, capture its JSON and
  nonzero status, send internal alerts only to a configured responder:

  ```sh
  docker compose --env-file "$STAGE7_ENV" -f deploy/stage7/compose.yaml --profile ops run --rm --no-deps monitor
  ```

  Assess freshness against the 45 sec heartbeat and 60 sec due-work thresholds.
  The report exposes only counts/ages; watch terminal dead and indeterminate,
  stale leases, stale events, legacy outbox, and missing or degraded
  cache/DB/API. No customer identifiers/payloads or health paths with secrets.
  Isolate access logs; redact query strings, auth, traces with request bodies,
  and email/phone/file contents at ingress. Collect process restarts, HTTP 5xx
  counts, readiness, worker stderr and monitor receipts to controlled retention.
  Set an independent HTTPS probe for public frontend and API e.g. every minute
  for at least a complete rolling 30 days, multi-region with verified clocks;
  archive observations, count unsuccessful expected intervals rather than omit
  outages, and distinguish planned windows and missing data in the report.
  Monthly availability = successful intervals / expected intervals; 99.5% is
  **a target**, not guaranteed or verified by a smoke test.

## Back up, restore and roll back

- Put the host in a short controlled synthetic quiet window: pause seed jobs,
  external browser tests and new inputs, stop worker and retention to avoid
  changing restore witnesses. Do not stop an active production process.
  In an existing backup dir owned by the operator and mode 0700 on an encrypted filesystem outside the
  repo, run only against this named local synthetic Compose project:

  ```sh
  python deploy/stage7/backup_stage7.py --confirm-isolated-synthetic --private-env "$STAGE7_ENV" --output "$STAGE7_BACKUP_DIR"
  ```

  CLI uses a matched container client, custom archive, checksum, fresh separate
  restore DB, `ON_ERROR_STOP`, counts, a gateway-session witness and an additional SHA-256
  over 12 protected synthetic cohorts (including bookings, attachments and demo
  transfers). This is a selected content witness, not complete logical equivalence.
  Resumes should happen under a separate operator step (start worker and
  retention, confirm their fresh health checks). Archive contains encrypted app values and
  fixture secrets/hashes: never put it in a conventional shared artifact or
  Git. Store deployment secret versions separately in approved secret custody.
  Back up private external blobs and object versions separately if storage is
  later enabled. Monitor age of **last verified restore receipt**, not existence
  of a dump; proposed staging cadence once daily and restore rehearsal at
  every migration or weekly. If a backup or receipt is missing/stale, alert a
  responsible operator; plan and record approved RPO/RTO. For automated receipt
  checking, mount the encrypted receipt/archive directory **read-only** into the
  monitor with a host-specific verified ownership/UID mapping. Pass the most
  recent verified receipt path as `--restore-receipt /approved/receipt.json
  --max-restore-age-hours 192`. With no receipt argument the report explicitly
  says `not_requested`; an omitted mount does not count as verified. The frequent
  check confirms the protected archive exists and the successful rehearsal receipt
  is recent; it does **not** re-read archive bytes. Schedule a separate daily
  check with the same read-only mount: append `--verify-restore-archive` to
  `python manage.py stage7_probe --restore-receipt /approved/receipt.json
  --max-restore-age-hours 192`. This streams SHA-256; alert on nonzero status
  (including `backup_restore_checksum_mismatch`). A matching checksum does not
  replace periodically restoring to a fresh database. No automated data deletion.
- Application rollback preserves the upgraded DB if the known previous binary
  is tested against the forward-compatible schema; otherwise retain writes,
  stop intake and forward-fix or use an owner-approved point-in-time plan with
  data reconciliation. Do not run `down -v`, `flush` or reverse new migrations
  in a real environment without a verified restore and explicit authorization.
  The synthetic helper drops only its unique disposable restore DB, not source.
- A production plan separately verifies exact deployed frontend/backend SHA,
  takes a secure fresh *working* database backup with independent restore,
  proves old/new DB compatibility, and sets an owner-approved window,
  observability and rollback operator before any deploy. Do not reuse the
  synthetic passwords, domains, workload profile or fixtures.

A separate local five-phase rehearsal (`rollback-pair-rehearsal` evidence in
the Stage 7 report) checked both old and new binaries against the forward
schema, including protected ordinary browser reads/MFA. The candidate pair
returned `200 matched` through trusted local TLS. Candidate frontend with the
legacy backend returned `503 unverified` and must not be promoted, even though
common protected reads worked. Both binaries were returned to the previous
build without reversing migrations; synthetic gateway and demo witnesses
were unchanged. This evidence does not establish production compatibility.
The public pull-request Docker job checks the host loopback through the fixed
ingress proxy, the exact backend SHA, runtime
role, Redis and PostgreSQL persistence on restart, and a fresh worker
heartbeat without any permanent infrastructure.
