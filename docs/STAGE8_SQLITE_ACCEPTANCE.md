# Stage 8: acceptance on a synthetic SQLite database

This check is an additional compatibility gate, not a replacement for the
PostgreSQL CI or a test of the hosted PythonAnywhere instance. Baseline backend
revision: `a42cefe023a3530a543196b668c5cc2f6c0036bc`.

## Run

With Python 3.12 and the pinned requirements installed, run from the repository:

```sh
bash scripts/check-pythonanywhere-sqlite.sh
```

Supply `PYTHON_BIN` for a specific virtual environment. The script creates and
removes a temporary database, runs migrations and drift checks, verifies
`/ready/` reports no configured providers, and checks tenant boundaries,
plans and limits, CRM/integration fixtures, failure handling, OAuth contract
tests, and deployment helpers. It neither inherits application credentials
nor needs Redis, a worker, or a provider account. Measured on macOS: 78 tests,
74 passed, 4 skipped. The Ubuntu job has not run until a commit is pushed.

## Hosted acceptance

Use a separate synthetic-only database and deployment identity. Compare the
deployed frontend/backend SHAs before acceptance. Rehearse migrations and
restoration on a copy; do not use the above script as a command to migrate the
existing hosted database. Platform limits are
not assumed: verify the actual account and host capabilities before rollout.

Run a real browser through login/roles, CRM, calendar, chat, admin tariff/limit
changes, synthetic booking and synthetic message failure. Never report a
fixture event as message delivery, a real call, or a successful external login.
Only after separate approval use real providers, AI, billing, or real data.

SQLite checks prove application-level tenant controls in covered cases. They
do not prove PostgreSQL RLS, queues/worker availability, concurrency, real
delivery or production isolation. Keep the existing PostgreSQL restricted-role,
RLS, migration, recovery and concurrency gates. Keep real provider credentials
off the synthetic stand. Retention durations and public consent wording are
drafts for owner/legal review; no new automatic deletion is enabled by this
change. The separate full baseline suite on macOS was blocked by the PDF
worker address-space limit (RLIMIT_AS); keep that limit and verify on Linux.
