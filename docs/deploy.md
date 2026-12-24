# Hosted deployment runbook (Cloud Run + Cloud SQL, LinkedIn through scraper0)

Audience: the person who deploys and runs sales0 for the team. Everything here is written for the existing Google
Cloud project `ai-agent-boilerplate0`, region `us-central1`, with the existing Cloud SQL instance `ai-agent-db`
(PostgreSQL 17, private IP `10.110.112.7`, `db-f1-micro`).

Live service: https://sales0.smalltech.in . The Cloud SQL database is the team's **single source of
truth**; SQLite is only for local development and the automated tests. There is no in-app scheduler: jobs are buttons in the
UI, except the hourly reply check. LinkedIn is read by the scraper0 runner app on each person's own computer.

## 1. Architecture in one picture

```
 team browsers ──https──▶ Cloud Run service `sales0` (min 0 / max 1 instance, 15 min request timeout)
                              │  Direct VPC egress (private-ranges-only)
                              ▼
                   Cloud SQL `ai-agent-db` ── database `sales0`, role `sales0_app`  (shared instance, other DBs untouched)

 Cloud Scheduler ── every minute ──▶ /api/scraper0/tick   (one short step of each LinkedIn run in progress)
                 └─ every hour ────▶ /api/replies/tick    (check Gmail for replies)

 sales0 ──https, API key──▶ scraper0 ◀── the runner app on a person's computer (Windows / Mac)
                                          └─ logged-in Chrome profile, LinkedIn cookies: NEVER leave that computer
```

* **No timer inside the app.** Cloud Run only gives the
  container CPU while a request is open, so almost everything that is scheduled locally is a **manual button** that does its
  work **inside the request** (the page waits, the button shows "Working..."):
  sheet sync (`/sync`), reply check (`/replies`), digest build (`/digest`), suggestions (`/suggestions`), purge and
  the others on `/schedule` ("Run now").
* **Two exceptions, both called by Cloud Scheduler** (jobs in the infra repo): LinkedIn runs in progress
  (`sales0-scraper0-tick`, every minute, section 5e) and the reply check (`sales0-replies-tick`, every hour, section 5d).
* A manual action that could outlive a request is chunked: the reply check stops starting new work after
  `SALES0_HOSTED_ACTION_BUDGET_S` (default 240 s) and shows "More conversations remain - click Check now again".
  Discovery is not one request: it is a queued row that `/api/scraper0/tick` and the open Runs page move on in short steps.
* The hosted app owns the database, de-duplication (`seen_posts`, `linkedin_profiles`), Haiku triage, counters, the
  daily caps and the safety cool-down. The scraper0 runner owns only the browser.
* Local mode (`SALES0_MODE` unset) is unchanged: SQLite, in-process scheduler, in-process Chrome job.

## 2. What gets created (and nothing else)

`deploy/deploy.sh` (dry run by default) creates exactly:

| Resource | Name |
|---|---|
| Cloud SQL role (on the existing instance) | `sales0_app` |
| Database (created by the app itself at first boot, owned by `sales0_app`) | `sales0` |
| Secret Manager secrets | `sales0-db-password`, `sales0-secret-key`, `sales0-worker-token`, `sales0-mcp-token`, `sales0-router0-api-key`, `sales0-google-client-secret`, `sales0-zer0-client-secret` (plus `sales0-secret-key-previous` only while rotating the secret key, section 10a; created by hand, never by `deploy.sh`) |
| Runtime service account | `sales0-run@ai-agent-boilerplate0.iam.gserviceaccount.com` (created in the infra repo; `deploy.sh` variable `SA`). The service runs as this account, not the default compute account |
| IAM | `secretmanager.secretAccessor` for `sales0-run@` on those secrets only |
| Cloud Storage bucket | `sales0-files` (already created; us-central1, Standard, uniform bucket-level access, public access prevention enforced, default soft delete) - outreach attachments (deck PDFs) |
| IAM (bucket) | `roles/storage.objectAdmin` for the same service account on **that bucket only** |
| Cloud Run service | `sales0` (min 0, max 1, timeout 900 s, Direct VPC egress `default`/`default`, `private-ranges-only`) |
| Artifact Registry image | pushed by `gcloud run deploy --source` into the existing repo `cloud-run-source-deploy` |

It does not create a Cloud SQL instance, the Cloud Scheduler jobs (infra repo), a VPC connector, or touch the other databases.

Why the database is created by the app: the instance is private-IP only, so nothing outside the VPC can run `CREATE
DATABASE`, and a database made with `gcloud sql databases create` is owned by `postgres` (then `sales0_app` could not
create tables in it). A role made with `gcloud sql users create` is a member of `cloudsqlsuperuser` (has `CREATEDB`),
so at first boot (`SALES0_AUTO_MIGRATE=true`) the app connects to the `postgres` database as `sales0_app`, runs
`CREATE DATABASE sales0` (making `sales0_app` the owner) and then `alembic upgrade head`, under a PostgreSQL advisory
lock so two overlapping instances cannot race.

## 3. First deploy

Prerequisites on the machine that runs the script: `gcloud` logged in with rights on the project, `openssl`, and the
two values that cannot be generated:

```bash
export GOOGLE_CLIENT_SECRET_FILE=path/to/google_client_secret.json   # a *Web application* OAuth client (section 6)
```

1. **Review**: `deploy/deploy.sh` (dry run: prints every command, executes nothing).
2. **Apply**: `deploy/deploy.sh --apply`. Steps can be run alone: `--step secrets`, `--step db-user`, `--step bucket`,
   `--step deploy`, `--step verify`. Every command is guarded ("create only if missing"), so re-running never rotates a secret or
   re-creates the role, and a failed run can simply be repeated.
3. The service is reached only at `https://sales0.smalltech.in` (Cloud Run domain mapping; deploys pass `--no-default-url`,
   so there is no `run.app` URL). The script sets `SALES0_PUBLIC_URL` to it (Gmail redirect URI, secure cookies,
   allowed Host). Another domain: `PUBLIC_URL=https://your.domain deploy/deploy.sh --apply --step deploy`.
4. First boot takes a little longer (database creation + all migrations). `curl <url>/health` should answer
   `{"status":"ok","version":"<short commit>"}` (agent standard; 503 with `"status":"error"` when the database is down).
   The older `curl <url>/api/health` (`{"ok":true,"data":{"status":"ok"}}`) still works.

If the first boot logs `database bootstrap failed`, see "Troubleshooting".

### Environment the service needs

Set by the image / `deploy.sh` (nothing to do by hand):

| Variable | Source | Purpose |
|---|---|---|
| `SALES0_MODE=hosted` | image | enables hosted behaviour and the boot-time refusals below |
| `SALES0_HOST=0.0.0.0`, `SALES0_PORT` (from `$PORT`) | image | bind address |
| `SALES0_DATA_DIR=/tmp/sales0` | image | scratch only (nothing persistent lives on disk: it is in-memory and wiped on every restart / scale to zero) |
| `SALES0_ATTACHMENTS_BUCKET=sales0-files` | env (`deploy.sh`) | **where deck PDFs (email attachments) live**: object `decks/<sha256>.pdf`, read with the runtime service account's (`sales0-run@`) Application Default Credentials (no key file). Required in hosted mode: without it deck upload / approve / send refuse with `attachments_not_configured` instead of silently writing to `/tmp` |
| `SALES0_AUTO_MIGRATE=true` | image | create database + `alembic upgrade head` at boot |
| `SALES0_DB_HOST=10.110.112.7`, `SALES0_DB_NAME=sales0`, `SALES0_DB_USER=sales0_app`, `SALES0_DB_SSLMODE=require` | env | PostgreSQL connection (pool 2 + 2 overflow, recycled every 5 min) |
| `SALES0_PUBLIC_URL` | env | https URL of the service |
| `SALES0_VERSION` | env (`deploy.sh`: the checked-out commit, `git rev-parse --short=7 HEAD`; override with `VERSION=`) | reported by `GET /health` |
| `SALES0_GOOGLE_CLIENT_SECRET_PATH=/secrets/google/google_client_secret.json` | env | where the secret is mounted |
| `SALES0_DB_PASSWORD` | secret `sales0-db-password` | role password |
| `SALES0_SECRET_KEY` | secret `sales0-secret-key` | encrypts Gmail tokens, signs cookies. **Back it up**; losing it makes stored Gmail tokens unreadable |
| `SALES0_SECRET_KEY_PREVIOUS` | secret `sales0-secret-key-previous`, mounted **only when that secret exists** with an enabled version | key rotation only (section 10a): the old key, used to decrypt and to re-encrypt at boot |
| `SALES0_DATA_TOKEN` | secret `sales0-worker-token` (older name kept) | bearer token of `/api/data/*` (`pull-data` / `push-data`); optional |
| `SALES0_SCHEDULER_ACCOUNT` | env (`deploy.sh`: `sales0-scheduler@…`) | the Google service account the hourly reply check is signed as (section 5d) |
| `SALES0_MCP_TOKEN` | secret `sales0-mcp-token` | bearer token of the read-only `POST /mcp` endpoint Zer0 calls (see [mcp.md](mcp.md)); empty = disabled |
| `SALES0_ZER0_ISSUER`, `SALES0_ZER0_TENANT`, `SALES0_ZER0_CLIENT_ID` | env (`deploy.sh`: `ZER0_ISSUER`=https://zer0.smalltech.in, `ZER0_TENANT`=smalltech, `ZER0_CLIENT_ID`=sales0; always set) | Zer0 identity ([zer0-identity.md](zer0-identity.md)): the only login, and every MCP `tools/call` needs `X-Zer0-Identity` |
| `SALES0_ZER0_CLIENT_SECRET` | secret `sales0-zer0-client-secret` (created by `--step secrets` when `SALES0_ZER0_CLIENT_SECRET` is in the environment; always mounted) | OIDC client secret for "Sign in with Google" via Zer0 |
| `SALES0_LLM_API_KEY`, `SALES0_LLM_BASE_URL` | secret `sales0-router0-api-key`, env `https://api.router0.smalltech.in/v1` (`deploy.sh`: `LLM_SECRET`, `LLM_BASE_URL`; always set) | the AI provider: router0, smallTech's OpenAI-compatible gateway (see "AI provider: router0" below). |
| Google OAuth client JSON | secret `sales0-google-client-secret` (file mount) | per-member Gmail OAuth |

Optional: `SALES0_ADMIN_EMAIL` / `SALES0_ADMIN_NAME` (first admin; default `admin@smalltech.in`),
`SALES0_TRUSTED_PROXIES` (see Risks), `SALES0_MONTHLY_SPEND_CAP_USD`, `SALES0_HOSTED_ACTION_BUDGET_S`,
`SALES0_REPLY_TICK_MINUTES`, `SALES0_DB_POOL_SIZE` / `SALES0_DB_MAX_OVERFLOW`, and (opt-in, blank by default)
`SALES0_SHEET_CLIENT_SOURCING_ID` / `SALES0_SHEET_METRICS_ID` to enable the read-only sheet sync. The full table is in the README.

The app **refuses to boot** in hosted mode (clear message, exit code 2) unless: the database is PostgreSQL, a secret key
is set, `SALES0_PUBLIC_URL` is https, `SALES0_LINKEDIN_MODE` is `live`, and all four
`SALES0_ZER0_ISSUER` / `_TENANT` / `_CLIENT_ID` / `_CLIENT_SECRET` are set ("Sign in with Google" via Zer0 is the only
login; there is no password login and no fallback). Open mode is impossible.

### AI provider: router0

Every LLM call, hosted or local, goes through router0 (`https://api.router0.smalltech.in/v1`, the default
`SALES0_LLM_BASE_URL`), smallTech's OpenAI-compatible LLM gateway; sales0 has no direct Anthropic code (the adapter and
the `anthropic` SDK were removed 2026-12-02). With sales0's router0 key in `SALES0_LLM_API_KEY` and `SALES0_LLM_MODEL`
(default `claude-haiku-5-5`), router0 is the provider for every request:

- Every model the app uses is sent by its own name: `SALES0_LLM_MODEL` for triage, drafting and the rest,
  `SALES0_RESEARCH_MODEL` (`claude-sonnet-5-5`) for the research brief, `SALES0_KEYWORD_IDEAS_MODEL` (`claude-opus-5-5`)
  for keyword ideas. Each call is priced with that model's `SALES0_*_PRICE_*` settings (list prices: Haiku 5.5
  $0.10 / $0.50, Sonnet 5.5 $2 / $10, Opus 5.5 $4 / $20 per million tokens), so the Costs page and the monthly spend
  cap keep working. Prompt caching is not used on this path.
- The AI settings page shows "Set by the deployment" read-only (with a Test button) and refuses to save.
- Prospect research has no web search (it was an Anthropic server tool): it uses the website, LinkedIn and our records,
  and the Research card says so. This was an explicit decision when switching.
- The server refuses to boot without `SALES0_LLM_API_KEY`.

The key lives in Secret Manager `sales0-router0-api-key` (accessor: `sales0-run@` only; created from a router0 service
token). `deploy.sh` always mounts it and sets the base URL. A local run puts the same kind of key in `.env`.

**Checking it end to end.** `python -m sales0.cli check-llm --record` makes one tiny call to the provider in use through
the app's own AI check and records it in `llm_calls` (feature `ping`, on the Costs page); it prints
`LLM OK recorded llm_calls.id=... model=... cost_usd_micros=...` or exits 1. Hosted it needs the service's database
and secrets, so run it as a throwaway Cloud Run job from the service's image, with the service's env, secrets, service
account and VPC settings, `--command python --args=-m,sales0.cli,check-llm,--record`, then delete the job.

### Zer0 sign-in (one Google login for every agent)

Always on, the only login. Setup: register client `sales0` in Zer0 with redirect URI
`https://sales0.smalltech.in/auth/zer0/callback` and run
`SALES0_ZER0_CLIENT_SECRET=<value> bash deploy/deploy.sh --apply --step secrets` once; every deploy then sets the Zer0
settings (`ZER0_ISSUER` defaults to `https://zer0.smalltech.in`; the GitHub variable `SALES0_ZER0_ISSUER` may override
it). The login page offers only "Sign in with Google"; people keep their account and Gmail connection (matched by
e-mail). Every `/mcp` `tools/call` must carry a valid `X-Zer0-Identity`. See [zer0-identity.md](zer0-identity.md).

## 4. First admin and teammates

1. In Zer0, give the people who use sales0 a role (Zer0 `admin` = sales0 admin, `editor` / `viewer` = member; a viewer
   is read-only).
2. Open the service URL and press **Sign in with Google**. The first sign-in matches an existing member by e-mail
   (`SALES0_ADMIN_EMAIL`, default `admin@smalltech.in`, is seeded as admin) or creates one; the role follows Zer0 at
   every sign-in.
3. **Users** page (admins): add a teammate ahead of their first sign-in if you want to assign data to them early, and
   deactivate people who leave. Nothing is e-mailed and there are no passwords.
4. Add keywords and offerings on **Setup** (or use "Add suggested keywords").

## 5. Reading LinkedIn (the scraper0 runner app)

The hosted app has no browser. Each LinkedIn account is read by the **scraper0 runner app** on its owner's computer
(Windows or Mac), with that person's own login, which never leaves the computer.

1. In scraper0, open **Local runners** (https://scraper0.smalltech.in/app/runners), download the app, install it and pair it.
2. Press **Sign in** in the app and log in to LinkedIn once.
3. In sales0, **Setup → LinkedIn accounts**: enter the person's scraper0 email, press **Read through scraper0**, then
   **Check scraper0** (runner online, signed in, page loads used today).

* **Runs → Queue a run** asks scraper0 for one search per keyword. `/api/scraper0/tick` (every minute) and the open Runs
  page move the run on; the hosted app stores and triages every batch, so counters and the inbox fill in as it goes.
  **Stop run** ends it after the page being read; **Cancel queued run** drops one that has not started.
* A run nobody has moved on for `SALES0_SCRAPER0_STALE_S` is ended; the next run continues with the keywords it had not
  reached.
* **Safety stops are shared.** A rate limit, captcha, checkpoint or logout is recorded by the hosted app: the whole team
  sees the cool-down ("Next run allowed after HH:MM") and no run starts until it ends. Fix it in the runner app.
* There are no Connect LinkedIn / Re-check buttons and no cookie paste here: they need a browser on the server.

### 5a. One-off: move existing local data to the hosted database (`push-data`)

The hosted database is private-IP only, so the laptop pushes its SQLite file THROUGH the hosted app
(`POST /api/data/import/*`, bearer token, hosted mode only).

```bash
export SALES0_DATA_SERVER_URL=https://sales0.smalltech.in
export SALES0_DATA_TOKEN="$(gcloud secrets versions access latest --secret sales0-worker-token --project ai-agent-boilerplate0)"
uv run sales0 push-data --source ~/path/to/sales0-run/data/sales0.db --dry-run   # counts only, sends nothing
uv run sales0 push-data --source ~/path/to/sales0-run/data/sales0.db             # the real push
```

* The source is **never modified**: it (and its `-wal`/`-shm`) is copied to a temp dir and, if behind, only the copy is
  migrated to the current schema.
* Rows keep their ids and go parent-first (keywords, profiles, runs, seen posts, enquiries, hits, sources, LLM calls,
  status history, offerings, competitors, digests, CRM tables). It is an **upsert by primary key, so re-running is
  safe** (nothing is duplicated); the last step moves PostgreSQL id sequences past `MAX(id)` and prints
  `local -> hosted` row counts per table.
* **Not pushed:** team members and their sessions/password tokens/Gmail tokens (the hosted app has its own accounts;
  actor references such as "who added this keyword" are re-mapped by e-mail, or left empty), the LinkedIn account row
  and legacy session (cool-down/counter state of that machine), scheduled jobs, app_meta, sheet source/sync
  state. Seeded reference rows (offerings, competitors) are overwritten by your local versions.
* **Raw capture:** posts keep `raw_text` forever by default (`SALES0_SEEN_RAW_RETENTION_DAYS=0`; a value above 0
  enables the purge job). Pushed posts have their purge date cleared under that default. The new `seen_posts` columns
  (`posted_date`, `truncated`, `link_kind`, `search_url`, `raw_card` JSON) are copied when the source has them; a source
  from before they existed is migrated on its copy and those columns stay empty.

* **Deck files (attachments):** after the rows, each deck PDF found locally (`<folder of the .db>/decks/<sha256>.pdf`,
  else `SALES0_DATA_DIR/decks/`) is sent one deck at a time in pieces of at most 4 MB (each request under the 8 MB
  cap); the hosted app writes it to the attachments bucket, so the laptop needs no Google credentials. A deck whose file
  is not found locally stays "file missing - upload again" on the hosted Decks page. Re-running skips files already
  in the bucket.

### 5c. Work on the UI against real data (pull-data)

The reverse of 5a, for developers: copy the hosted database into a LOCAL SQLite file and run the app on it. Read-only
against production (`GET /api/data/export/manifest` and `/export/batch`, hosted mode only, bearer
`SALES0_DATA_TOKEN`, constant-time compare; PostgreSQL transactions are `SET TRANSACTION READ ONLY`).

```bash
export SALES0_DATA_SERVER_URL=https://sales0.smalltech.in SALES0_DATA_TOKEN=...          # same two variables as push-data
uv run sales0 pull-data --out data/pulled/sales0.db [--tables a,b] [--force]    # refuses to overwrite without --force
data/pulled/run.sh                                                              # the app on http://127.0.0.1:8780
```

* **Same schema only.** The local file is created by `alembic upgrade head` of YOUR checkout; if the server's revision
  differs, the pull stops before writing anything ("update the repo" / "the server is behind"). Deploy first or check
  out the deployed commit.
* **What comes across:** every table in the push-data plan, parent-first, paged by primary key (<= 1000 rows and ~4 MB of
  JSON per page), with exact counts verified per table at the end (progress prints counts only, never row contents).
  Rows are inserted with foreign keys off (the live server keeps changing between pages) and checked afterwards; a
  handful of dangling references from changes made mid-pull is reported as a warning, re-run to refresh.
  `raw_card` / `raw_text` are included; they are dropped only from a single row that alone exceeds the page cap.
* **Never exported:** `team_members` (and so every password hash), `member_sessions`,
  `gmail_connections`, `reply_poll_state`, `linkedin_accounts`, `linkedin_session`, `scheduled_jobs`, `app_meta`,
  `sheet_sources`, `sheet_sync_state` (the `data_import.SKIP` set). Deck PDFs stay in GCS: only the metadata rows come
  across, so the local Decks page says "file missing". Actor columns ("who did this") all point at ONE local admin,
  `admin@local.test`, whose random password is printed once.
* **Cannot send or scrape.** `run.sh` sets `SALES0_MODE=local`, `SALES0_SCHEDULER_ENABLED=false`,
  `SALES0_REPLY_POLL_MINUTES=0`, `SALES0_SHEET_SYNC_MINUTES=0` (no background work), `SALES0_LINKEDIN_MODE=fixture` (a
  "run" talks to the built-in fake LinkedIn on localhost, never linkedin.com), `SALES0_GMAIL_DAILY_SEND_CAP=0`, and a data
  directory (`data/pulled/`) with no Google token or client secret and no Gmail connection row. The router0 key defaults
  to a dummy, so AI buttons fail harmlessly; `export SALES0_LLM_API_KEY=...` before `run.sh` to use them (prompts then
  contain the real data). Settings still come from your repo `.env` for anything `run.sh` does not set (an exported empty
  value cannot blank a `.env` entry), so keep production credentials out of it.
* **The file holds real personal data.** `data/` is git-ignored (`data/pulled/` explicitly); never commit, share or back it
  up to a shared place. Delete it when done.

### 5d. Replies: the hourly check

The Cloud Scheduler job `sales0-replies-tick` (infra repo, `product_sales0.tf`) calls `POST /api/replies/tick` every hour.
Its calls are signed by Google as the service account `sales0-scheduler@…` (no roles; no secret to store or rotate), and the
app accepts only that account (`SALES0_SCHEDULER_ACCOUNT`) with a token made for that very address. The app checks at most
once per `SALES0_REPLY_TICK_MINUTES` (60) and spends at most 90 s; members it did not reach come first next time.
**Health** (`/status`) shows the last check and warns when it is over 3 hours old. **Check now** on Replies works any time.

### 5b. Where attachments live

Deck PDFs are stored once per content (`decks/<sha256>.pdf`): on the hosted app in the bucket
`SALES0_ATTACHMENTS_BUCKET`, locally under `<SALES0_DATA_DIR>/decks/`. The `decks` table holds only metadata (name,
file name, size, sha256, which store, the key, a `content_missing` flag); a message references its deck by id and
the approval hash covers the bytes, which are re-read and re-verified at send time. Before this change hosted decks
were written to `/tmp` and lost on every restart; migration `q13_followch_3e7a6c58` marks those rows "file missing -
upload again" (Outreach > Decks), and uploading the same PDF again restores them in place.

## 5e. LinkedIn through scraper0: one-time setup

Every account of the hosted app reads LinkedIn through that person's scraper0 runner (section 5). What makes that work:

One-time setup (spec/capabilities/scraper0-backend.md):
1. Infra repo: secrets `sales0-scraper0-api-key` and `sales0-scraper0-tick-token` (containers + `sales0-run` access) and
   the paused Cloud Scheduler job `sales0-scraper0-tick` (`product_sales0.tf`).
2. A scraper0 API key (scraper0 dashboard → API keys) into Secret Manager, never printed:
   `pbpaste | gcloud secrets versions add sales0-scraper0-api-key --project ai-agent-boilerplate0 --data-file=-`
3. `deploy/deploy.sh --apply --step secrets` (adds the tick token if it has no version), then deploy (GitHub Actions or
   `--step deploy`): the service gets `SALES0_SCRAPER0_BASE_URL` and mounts the key and token once they have versions.
4. `deploy/deploy.sh --apply --step scheduler`: sets the job's bearer header from the token and resumes it. Every
   minute it calls `POST /api/scraper0/tick`, which advances hosted scraper0 runs; without it a run only moves while
   someone has the Runs page open.
5. In scraper0: the person pairs a runner, signs it in to LinkedIn, and an admin locks the LinkedIn read actions.

Turn it off: switch accounts back to "This app's browser"; `gcloud scheduler jobs pause sales0-scraper0-tick`.

## 6. Gmail OAuth (per member)

Gmail needs a **Web application** OAuth client (the Desktop type only allows loopback redirects). In the Google Cloud
console for the project that owns the OAuth consent screen:

1. Credentials -> Create credentials -> OAuth client ID -> **Web application**.
2. Authorised redirect URI, exactly: `https://sales0.smalltech.in/oauth/google/callback`
   (it must equal `SALES0_PUBLIC_URL` + `/oauth/google/callback`; no trailing slash).
3. Download the JSON to `data/google_client_secret.json` (gitignored) and make it the secret:
   `deploy/deploy.sh --apply --step secrets` (creates `sales0-google-client-secret` if missing). To replace it later:
   `gcloud secrets versions add sales0-google-client-secret --data-file=... --project ai-agent-boilerplate0`, then
   redeploy (`--step deploy`) so the instance restarts.
4. Each member connects their own Gmail on the **Team** page. While the consent screen is "External / Testing", add
   them as test users; refresh tokens then expire after 7 days (see `docs/gmail-setup.md`).

The OAuth "state" is kept in the instance's memory; with max-instances 1 and a 15-minute idle window this is fine for a
consent that takes a minute. If the instance scaled to zero in between, the callback says the sign-in expired: press
Connect again.

## 6a. Deploy from GitHub Actions (no gcloud needed)

`.github/workflows/deploy.yml` runs `deploy/deploy.sh --apply --step deploy` for you.

- **Automatic:** after the `CI` workflow passes on `main` (a merge), the same commit is deployed.
- **On demand, from any branch:** GitHub -> Actions -> *Deploy* -> *Run workflow* (choose the branch), or from a terminal / Claude Code session:
  `gh workflow run deploy.yml --ref <branch>` (add `-f dry_run=true` to only print the commands), then `gh run watch`.
  The workflow file must exist on `main` for the manual trigger to be listed.
- **Auth is keyless** (Workload Identity Federation): provider `sales0-github` in pool `github`
  (`projects/870371939888/locations/global/workloadIdentityPools/github/providers/sales0-github`), restricted to the repository
  `smallTechOrg/sales0`, impersonating the existing `zer0-deployer@ai-agent-boilerplate0.iam.gserviceaccount.com`.
  The deployed service runs as `sales0-run@ai-agent-boilerplate0.iam.gserviceaccount.com`, so the deployer needs
  `roles/iam.serviceAccountUser` on that account.
  No key is stored in GitHub. Nothing to configure in repository secrets.
- **Security note:** the deployer account can deploy Cloud Run services project-wide, and the provider trusts every branch of this
  repo (needed for manual deploys from branches). Anyone who can push a branch here can therefore run a deploy: keep write
  access to the repo limited to people you trust. To tighten later, change the provider condition to
  `assertion.repository=='smallTechOrg/sales0' && assertion.ref=='refs/heads/main'` (manual branch deploys then stop working).
- The workflow only deploys the app (build + Cloud Run + migrations on boot). Secrets, the database role and the bucket are
  one-time steps (`deploy.sh --step secrets|db-user|bucket`) and are not re-run.
- Migrations run on boot, so take a backup first for risky ones (section 8).

### Re-recording LLM cassettes

Tests that call the model replay recorded router0 responses (Chat Completions, recorded at the router0 client's HTTP
layer). If a prompt change makes CI fail with "no recorded LLM response", re-record locally with sales0's router0 key
in `SALES0_LLM_API_KEY`: `scripts/record_llm_cassettes.sh [paths]`. The cassettes were last fully re-recorded against
router0 on 2026-12-02.


## 7. Rollback

* **Code**: `deploy/deploy.sh rollback` lists the last revisions; `deploy/deploy.sh rollback sales0-00012-abc --apply`
  sends 100 % of traffic to that revision.
* **Schema**: migrations only add (this release adds the `workers` table and columns, nothing is dropped). Rolling the
  code back to the revision before this feature leaves the new tables/columns in place, which older code ignores. If a
  *later* release has a destructive migration, restore from a backup instead (below) - do not `alembic downgrade`
  against production without a backup.
* **A bad run**: it only ever adds enquiries to the review inbox; discard them there. Secrets are not rotated by
  re-running the script; to rotate one: `gcloud secrets versions add <name> --data-file=-`, then redeploy.

## 8. Backups

The database lives on the shared Cloud SQL instance, which has automated daily backups (start time 14:00 UTC,
7 retained, point-in-time recovery **off**). Check/trigger from a machine with access:

```bash
gcloud sql backups list --instance ai-agent-db --project ai-agent-boilerplate0
gcloud sql backups create --instance ai-agent-db --project ai-agent-boilerplate0   # before risky changes
```

A backup covers every database on the instance. To restore only `sales0` without touching the neighbours, export it:
`gcloud sql export sql ai-agent-db gs://<bucket>/sales0.sql --database sales0` (needs a bucket the instance's service
account can write) and import into a scratch database. Also keep `SALES0_SECRET_KEY` somewhere safe: the data is
useless for Gmail without it.

## 9. Cost

Rough, us-central1, a handful of users; check the billing console for real numbers.

* **Cloud Run**: min 0 instances, 1 vCPU / 1 GiB, billed per request-second. A few hours of use a day is cents per month;
  an open Runs tab polls every 3 s (keeps one instance warm only while the tab is open).
* **Cloud SQL**: nothing new - a database and a role on the instance that already runs (the cost is the existing
  `db-f1-micro`). Its connection limit (~25) is shared with the other services: sales0 keeps at most 4.
* **Secret Manager**: 7 secrets - well inside the free tier.
* **Cloud Build / Artifact Registry**: a few cents per deploy (image pushed to the existing repo).
* **Claude Haiku via router0**: same as local use; `SALES0_MONTHLY_SPEND_CAP_USD` still applies, and the **Costs** page shows it.

## 10. Operating notes and troubleshooting

| Symptom | Cause / fix |
|---|---|
| Boot exits with `Refusing to boot SALES0_MODE=hosted: ...` | The message lists what is missing; fix the env/secret and redeploy |
| `database bootstrap failed (OperationalError ...)` | The role cannot connect (password secret changed after the role was created: `gcloud sql users set-password sales0_app --instance ai-agent-db --password "$(gcloud secrets versions access latest --secret sales0-db-password)"`) or the VPC egress flags are missing |
| `permission denied to create database` | `sales0_app` lacks `CREATEDB` (not created via `gcloud sql users create`). Fix: have a `postgres` user run `CREATE DATABASE sales0 OWNER sales0_app;` from inside the VPC |
| Header says "LinkedIn runner offline" / "signed out" | Open the scraper0 runner app on that person's computer (or press Sign in there); Setup → **Check scraper0** says more |
| Header says "LinkedIn runner not set up", or a run answers "choose it for this account" | Setup → LinkedIn accounts → **Read through scraper0** (section 5) |
| "Replies: check is late" | The Cloud Scheduler job `sales0-replies-tick` is paused, missing or refused (section 5d); **Check now** on Replies works meanwhile |
| "Time budget used - click again" on Replies | Normal for a big mailbox: press Check now again |
| Slow first page after idle | Cloud Run cold start (min instances 0 by decision) |

Logs: `gcloud run services logs read sales0 --region us-central1 --project ai-agent-boilerplate0` (JSON lines; counts
only, no personal data).

### 10a. Rotating `SALES0_SECRET_KEY`

The key encrypts the stored Gmail tokens (`gmail_connections.token_encrypted`), LinkedIn sessions
(`linkedin_accounts.session_state`) and the AI provider key (`ai_provider_config.api_key_encrypted`), and signs cookies.
While `SALES0_SECRET_KEY_PREVIOUS` is set, decryption tries the current key and then the previous one, and **every
start re-encrypts those columns with the current key** (idempotent; also `uv run sales0 rotate-secret-key`). Only
counts are logged. Cookies signed with the old key stop verifying: everyone signs in again once.

1. Copy the current key into the previous-key secret (piped, never printed) and grant the runtime account access:
   ```bash
   gcloud secrets versions access latest --secret sales0-secret-key --project ai-agent-boilerplate0 \
     | gcloud secrets create sales0-secret-key-previous --project ai-agent-boilerplate0 --replication-policy=automatic --data-file=-
   gcloud secrets add-iam-policy-binding sales0-secret-key-previous --project ai-agent-boilerplate0 \
     --member=serviceAccount:sales0-run@ai-agent-boilerplate0.iam.gserviceaccount.com --role=roles/secretmanager.secretAccessor
   ```
2. Add a new version of the key: `openssl rand -base64 48 | tr -d '\n' | gcloud secrets versions add sales0-secret-key --project ai-agent-boilerplate0 --data-file=-`
3. Deploy (merge, or Actions -> Deploy). `deploy.sh` mounts `SALES0_SECRET_KEY_PREVIOUS` because the secret exists
   (the deployer account needs `secretmanager.versions.get` on it to see it; confirm the new revision lists the variable
   with `gcloud run services describe sales0 ... --format='value(spec.template.spec.containers[0].env)'`).
4. Check the boot log: `secret_key_rotation_column` (one line per column: `rotated`, `already_current`,
   `undecryptable`) and `secret_key_rotation_done`. `undecryptable` > 0 means a value opened with neither key (it is
   left as-is; that member reconnects Gmail / LinkedIn, or the admin re-enters the AI key).
5. Remove the old key: `gcloud secrets delete sales0-secret-key-previous --project ai-agent-boilerplate0`, then deploy again
   (`--set-secrets` replaces the whole set, so the variable disappears). Disable the old version of `sales0-secret-key`.

Locally: put the old value in `SALES0_SECRET_KEY_PREVIOUS`, the new one in `SALES0_SECRET_KEY`, run
`uv run sales0 rotate-secret-key` (prints counts; exit 1 if anything was undecryptable), then delete the PREVIOUS line.

## 11. Risks and known limits

* **Cold start + in-memory state.** Gmail OAuth state lives in the instance's memory. Max instances is 1 so it is
  consistent; a scale-to-zero in the middle of an OAuth consent forces a retry.
* **Client IP.** Behind Cloud Run every request arrives from the front end, so unless `SALES0_TRUSTED_PROXIES` lists
  that peer, logs and sessions record the front end's address. Set it to exactly that range; never `0.0.0.0/0` (it
  would let clients spoof their IP).
* **Public invoker.** The service is deployed with `--allow-unauthenticated` (the app has its own login, and the machine
  routes check their own bearer token). If an organisation policy forbids `allUsers` as invoker the deploy step fails with a
  clear error; the alternative (IAP) is not built.
* **Data token.** `/api/data/*` reads and writes the whole database and has no rate limit; the token is 36 random bytes,
  which is not guessable. Rotate it by adding a secret version and redeploying.
* **Shared db-f1-micro.** Every service on the instance shares its small connection and memory budget. sales0 uses a
  pool of 2 (+2 overflow) per process and at most one process.
* **LinkedIn account risk** is unchanged (README, "LinkedIn on a server"); reading from the person's own computer and
  connection is the safer arrangement, which is why it happens in the scraper0 runner app.
* **Unverified without cloud access**: the Dockerfile has not been built in an environment with a Docker daemon, and
  the Cloud SQL `CREATEDB` bootstrap, Direct VPC reachability and `sslmode=require` could only be checked against a
  local PostgreSQL 17, not the real instance. The first `--apply` is therefore also the first real test; the steps are
  idempotent so a failed attempt can be repeated.
