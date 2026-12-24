# Capability: Hosted Deployment (Cloud Run + PostgreSQL, LinkedIn through scraper0)
**Deploy phase** · code: `config.py` (`SALES0_MODE`), `db/{engine,bootstrap,pgseq,locks}.py`, `services/{hosted_runs,scraper0_driver}.py`, `web/routes/{scraper0,replies_tick,data_api}.py`, `datacopy/`, `Dockerfile`, `deploy/deploy.sh` · migration `p10_worker_e6c2b9d4` · runbook `docs/deploy.md`

## What It Does
The same app runs as a shared team service on Cloud Run with its data in PostgreSQL (a database on an existing Cloud SQL instance) while LinkedIn is read on each person's own computer by the scraper0 runner app, with that person's own login ([scraper0-backend.md](scraper0-backend.md)). Local mode (`SALES0_MODE` unset) is unchanged.

The first version read LinkedIn with a program on a laptop (`sales0 worker`). It is gone, with its API (`/api/worker/*`), its Setup card and its settings; the `workers` table stays in the database, unused, so an older version can still run on it.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| `SALES0_MODE=hosted`, `SALES0_SECRET_KEY`, https `SALES0_PUBLIC_URL`, a login | env | Cloud Run env + Secret Manager | Yes (boot refuses otherwise) |
| `SALES0_DB_HOST/PORT/NAME/USER/PASSWORD/SSLMODE` or `SALES0_DATABASE_URL` | env | Cloud Run | Yes (PostgreSQL) |
| `SALES0_AUTO_MIGRATE=true` | env | image | create the database if missing + `alembic upgrade head` at boot under an advisory lock |
| `SALES0_SCRAPER0_BASE_URL`, `SALES0_SCRAPER0_API_KEY`, `SALES0_SCRAPER0_TICK_TOKEN` | env | Cloud Run env + Secret Manager | to read LinkedIn |
| `SALES0_SCHEDULER_ACCOUNT` | env | `deploy.sh` | for the hourly reply check |
| `SALES0_DATA_TOKEN` (+ `SALES0_DATA_SERVER_URL` on the developer's machine) | env | Secret Manager | for `sales0 pull-data` / `push-data` |

## Outputs
Queued/running/finished `scrape_runs` rows, enquiries/seen posts exactly as in local mode, and the runner's state in the header, on Setup, Runs and Health.

## Business Rules
- **No timer in the app.** In hosted mode the scheduler thread, the reply poller thread and the sheet-sync interval are never started (`scheduler_enabled`, `reply_poll_minutes`, `sheet_sync_minutes` are forced off). A job is a manual "Run now" that does its work inside the request (the sheet sync runs on the request thread; the reply check stops at `SALES0_HOSTED_ACTION_BUDGET_S` and says "click again"). Cloud Scheduler (infra repo) calls two routes: `POST /api/scraper0/tick` every minute (one bounded step of each LinkedIn run) and `POST /api/replies/tick` every hour ([reply-tracking.md](reply-tracking.md)).
- **Discovery = a queued row.** `POST /runs` only inserts a `queued` run (caps and cool-down checked). The step driver claims it (`hosted_runs.claim_run`: caps and cool-down checked again, keywords planned, `running`), then per keyword stores the posts scraper0 returned in batches (`upload_posts`, per-keyword `seq`, idempotent: dedupe on `seen_posts`, Haiku triage inside that request, answer = the permalinks it wants and whether to continue), attaches permalinks (`upload_links`), closes the keyword with a final batch, and `complete`s the run with `finished|safety_stop|session_missing|open_failed|cap_hit|cancelled|crashed`; the run ends exactly as a local one does (status, `abort_reason`, cool-down, account state, skipped keywords).
- **Every account reads through scraper0.** The hosted app has no browser: an account that is not on scraper0 cannot start a run (409 `scraper0_required`, with the fix), a run queued before that is ended with the same message, and Setup offers scraper0 only (choosing the browser is refused, 409 `hosted_mode`).
- **Resilience.** A run nobody has stepped for `SALES0_SCRAPER0_STALE_S` is ended (no cool-down). Admins can Stop a running run (honoured at the next step) or cancel a queued one.
- **Not available hosted** (409 `hosted_mode`): Connect LinkedIn, Re-check, cookie paste. LinkedIn cookies and the Chrome profile never leave the person's computer.
- **Machine routes** are outside the login and check their own bearer: `/api/scraper0/tick` a shared token, `/api/replies/tick` a Google-signed token of `SALES0_SCHEDULER_ACCOUNT`, `/api/data/*` (`pull-data` / `push-data`) `SALES0_DATA_TOKEN`. Not configured = 404; wrong = 401.
- **Boot refusals** (`check_startup`): SQLite, missing secret key, non-https public URL, open mode, fixture LinkedIn mode.
- **PostgreSQL.** Portable migrations, small pool (2 + 2), `SELECT ... FOR UPDATE` on the accept path, sequences moved past seeded ids (`db/pgseq.py`).

## Edge Cases
Two instances booting at once (advisory lock); two instances claiming the same run (one wins); a replayed batch; an out-of-order batch (409 `out_of_order`); an admin Stop while a page is read; the hosted app redeployed mid-run; a cool-down started after a run was queued; a company page queued for the old laptop worker (ended: "press Research again").

## Acceptance
`tests/integration/hosted/` (claims, uploads, driver steps, limits, stop, stale, watch, Setup and Runs, reply tick, data copy), `tests/integration/db/test_pg_bootstrap.py`, `tests/unit/{test_hosted_config.py,datacopy/}`; the whole unit+integration suites also run on PostgreSQL with `SALES0_TEST_POSTGRES_URL`.
