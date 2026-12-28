# Reading LinkedIn through scraper0 (SMA-187 Phase 4)

sales0 has two ways to read LinkedIn for an account: **scraper0**, which sends each read to the person's own paired
scraper0 runner, and, in local mode only, its own browser (the default there). The hosted app has no browser: every account
reads through scraper0. The choice is per account, in **Setup → LinkedIn accounts**. Only three read actions are ever sent:
`search_posts` (keyword discovery, one call per pass), `recent_activity` (prospect watch, one call per profile) and
`company_page_text` (the company page for research). sales0 never posts, connects or messages through scraper0.

Design: `spec/architecture.md` → "## scraper0 backend (SMA-187 Phase 4)"; behaviour and the reaction table:
`spec/capabilities/scraper0-backend.md`; the binding wire contract lives in the scraper0 repo
(`spec/sales0-integration.md`).

## 1. Configure sales0

All settings are optional; without the first two, scraper0 is off: local accounts read with the browser, and the hosted app
cannot read LinkedIn.

| Variable | Default | Purpose |
|---|---|---|
| `SALES0_SCRAPER0_BASE_URL` | unset | scraper0's origin, e.g. `http://127.0.0.1:5001` (local) or `https://scraper0.smalltech.in`. Must be `https://`, or `http://` only for `127.0.0.1` / `localhost` / `::1` |
| `SALES0_SCRAPER0_API_KEY` | unset | the scraper0 tenant API key (`s0k_…`), sent as `X-API-Key`. A secret: never logged, rendered or printed |
| `SALES0_SCRAPER0_TIMEOUT_S` | `15` | per-request read / write timeout |
| `SALES0_SCRAPER0_CONNECT_TIMEOUT_S` | `5` | connect timeout |
| `SALES0_SCRAPER0_MAX_RETRIES` | `3` | retries of a GET on a transient failure (a submit is retried only when it never reached scraper0) |
| `SALES0_SCRAPER0_POLL_S` | `5` | seconds between polls of one scraper0 job; also the hosted Runs page step interval |
| `SALES0_SCRAPER0_STEP_BUDGET_S` | `20` | hosted: one step starts no new unit after this many seconds |
| `SALES0_SCRAPER0_UPLOAD_BATCH` | `8` | hosted: posts registered + triaged per step |
| `SALES0_SCRAPER0_SHORT_LINK_BUDGET_S` | `8` | total seconds one keyword's `lnkd.in` short-link resolution may take |
| `SALES0_SCRAPER0_STALE_S` | `1800` | hosted: a scraper0 run with no step for this long ends "nobody kept it going" |
| `SALES0_SCRAPER0_TICK_TOKEN` | unset | bearer token (≥ 32 chars) for `POST /api/scraper0/tick`; unset = that route is 404 |

The README's generated env table (`uv run python -m sales0.cli env-docs`) is the authoritative list.

Locally, put them in `.env`:

```bash
SALES0_SCRAPER0_BASE_URL=http://127.0.0.1:5001
SALES0_SCRAPER0_API_KEY=s0k_...            # from the scraper0 dashboard, API keys
SALES0_SCRAPE_MAX_KEYWORDS_PER_RUN=2       # optional: a short first run
```

Hosted: the key goes into Secret Manager and is mounted as `SALES0_SCRAPER0_API_KEY`; the base URL (and the optional
tick token, also a secret) are set the same way as the other hosted settings (`docs/deploy.md`; cloud resources are
changed through the infra repo, not from here).

## 2. Pair a scraper0 runner (once per person)

On the machine whose LinkedIn account will be read, in a checkout of the scraper0 repo:

1. In the scraper0 dashboard (`http://127.0.0.1:5001` locally) → **API keys** → create a key for the workspace; that
   is `SALES0_SCRAPER0_API_KEY`. → **Local runners** → **Add local runner** gives a pairing code.
2. `uv run scraper0 agent pair <CODE> --server http://127.0.0.1:5001` (the hosted scraper0 URL for production).
3. `uv run scraper0 agent login linkedin-com`: sign the runner's Chrome profile in to LinkedIn by hand (2FA included).
   Stop `agent run` first if it is running.
4. Keep `uv run scraper0 agent run` running while sales0 should read.

The runner is matched by the person's scraper0 sign-in email (`run_as`). By default sales0 uses the email of the
account's owner member; set **scraper0 email** in Setup when it differs.

## 3. Check from the command line (optional, read-only)

```bash
uv run python -m sales0.cli scraper0-check --account 1
# Runner 'asha-mbp' online · LinkedIn signed in · 123 / 2000 page loads today
```

Without a read flag: one `GET /v1/runners` and nothing else; nothing is read from LinkedIn and nothing is written to
the database. The line is Setup's **Check scraper0** wording, with "that machine" in place of the email. Add exactly
one of the following for a single small live read (one LinkedIn page load), printed as counts only (never post text,
the email or the key): the read sends a second `GET /v1/runners` (the read's own pre-flight) and then the one call.

```bash
uv run python -m sales0.cli scraper0-check --account 1 --keyword "hiring ai trainer"
# Runner 'asha-mbp' online · LinkedIn signed in · 123 / 2000 page loads today
# search_posts 'hiring ai trainer': posts 9 · new to sales0 7 · page loads 1 · stop no_growth
uv run python -m sales0.cli scraper0-check --account 1 --profile in/some-handle
uv run python -m sales0.cli scraper0-check --account 1 --company company/some-company
```

- `--keyword` sends ONE `search_posts` pass (the first date filter, the configured sort, no variants, at most
  `--max-posts`, default 10). "new to sales0" counts posts whose `source_ref` is not yet in `seen_posts`; nothing is
  stored or triaged, so a real run afterwards still sees them as new.
- `--profile` sends one `recent_activity` call; `--company` one `company_page_text` call (prints the text length).
- Short links are not resolved by the check (no request to `lnkd.in`).
- The check opens no database transaction that writes: a pause the runner reports is shown, not stored (press
  **Check scraper0** in Setup to store it).
- Exit codes: `0` ready (and the read succeeded), `1` the runner is not ready or the read stopped (the line names the
  fix; where scraper0's wording names the email, the line says "LinkedIn account <id>" instead), `2` configuration
  (scraper0 not configured, "no LinkedIn account <id>" for an unknown `--account`, "has no scraper0 email" when no
  email resolves, a malformed slug), `3` the database is not migrated.

## 4. Switch an account to scraper0

**Setup → LinkedIn accounts**, on the account row: **Reads through** = *scraper0 runner*, leave the email blank (the
owner's email) or type the scraper0 email, **Save**. Connect / Re-check / cookie paste disappear for that row (they are
browser actions). Press **Check scraper0**: one status line, green when the runner is online and signed in.

Without `SALES0_SCRAPER0_BASE_URL` and `SALES0_SCRAPER0_API_KEY` the row shows "scraper0 not configured" and the
choice is not offered.

## 5. Live end-to-end check (local sales0 → local scraper0 → your runner)

1. Start scraper0 on `:5001`, create the API key, pair the runner, `agent login linkedin-com`, keep `agent run` running
   (section 2).
2. Put the two settings in sales0's `.env` (section 1), start `uv run python -m sales0` and sign in as an admin.
3. `uv run python -m sales0.cli scraper0-check --account 1`, then once with `--keyword "<a keyword from Setup>"`.
4. Switch the account to scraper0 in Setup (section 4) and press **Check scraper0**. Stop `scraper0 agent run` and
   press it again: "offline - start `scraper0 agent run`"; start it again.
5. **Runs → Run now.** The step text says "through scraper0"; the scraper0 dashboard's jobs list shows one
   `search_posts` job per pass. The run ends "Run finished - scanned … · new … · relevant …", and a second run right
   after reports the same posts as already seen.
6. **Prospect watch:** track a person on a company page, then **Schedule → Profile watch → Run now**: one
   `recent_activity` job per profile.
7. **Research** on a prospect with a LinkedIn company page: "being read through scraper0", then "fetched <time>" after
   a minute; press **Research** again to use it.

Each keyword pass is one LinkedIn page load, counted in sales0's own daily budget
(`SALES0_SCRAPE_MAX_PAGELOADS_PER_DAY`) and in scraper0's (2,000 per person per India-time day, across all callers).

## 6. Switch back

Set **Reads through** = *This app's browser* and **Save**. Nothing was erased by the switch: the stored Chrome profile
or cookie session is used again on the next run. A run already running finishes on the backend it started with.

## 7. Hosted mode

- A hosted scraper0 run is not a thread: the app drives it in short steps (at most `SALES0_SCRAPER0_STEP_BUDGET_S`
  each) with its state in `scraper0_run_state`, so any instance can continue it after a redeploy.
- Steps run while someone has the **Runs** page open ("This page keeps the run going while it is open"; it posts
  `/scraper0/advance` every `SALES0_SCRAPER0_POLL_S`), or when something calls the tick endpoint:

  ```bash
  curl -sS -X POST "$SALES0_URL/api/scraper0/tick" -H "Authorization: Bearer $SALES0_SCRAPER0_TICK_TOKEN"
  # {"ok": true, "data": {"steps": 3, "claimed": 0, "runs": [42], "tasks": [], "elapsed_ms": 9123}}
  ```

  The route is 404 while the token is unset (and always in local mode); a wrong token is 401. In
  production the Cloud Scheduler job `sales0-scraper0-tick` (infra repo) calls it every minute.
- A run with no step for `SALES0_SCRAPER0_STALE_S` (30 min) is ended "Nobody kept the scraper0 run going …" with no
  cool-down; the next run continues with the keywords it had not reached.
- **Stop** on a driver-owned run cancels its in-flight scraper0 job once (the only `POST /v1/jobs/{id}/cancel` sales0
  ever sends); the posts read so far are kept.
- Prospect watch works hosted. An account that is not on scraper0 cannot start a run there; the message says what to set.
- The header light shows the runner of the default account's person: online, offline, signed out, not paired.

## 8. Troubleshooting (what each scraper0 answer does in sales0)

| scraper0 says | sales0 does | Fix |
|---|---|---|
| `runner_not_found` (404) | run fails "no scraper0 runner is paired for <email> in this workspace" | `uv run scraper0 agent pair`, or fix the scraper0 email in Setup |
| `runner_offline` | run fails "<email>'s scraper0 runner is offline" | start `uv run scraper0 agent run` on that machine |
| `runner_session_missing` | not logged in: run fails, account not connected, no cool-down | `uv run scraper0 agent login linkedin-com` on that machine |
| `runner_needs_login` | safety stop `logout`: run aborted, account needs attention, cool-down | `uv run scraper0 agent login linkedin-com`, then wait out the cool-down |
| `site_rate_limited` / `site_captcha` / `site_checkpoint` | safety stop (`rate_limited` / `captcha` / `checkpoint`): partial posts kept, run aborted, sales0's cool-down (60 / 15 min) and scraper0's pause stored, the later applies | resolve a captcha / check by hand in the runner's Chrome window; wait for the pause |
| 429 `limit: "cooldown"` | the pause is stored on the account; runs and tasks refused until then | wait; **Check scraper0** shows the end time |
| 429 `limit: "interval"` | waits and resends the same call (up to 5 times) | none (calls less than 20 s apart) |
| 429 `limit: "page_loads"` / `"daily"`, job `page_budget` | keyword ends `page_budget`, run ends "Daily page-load limit reached" | wait for the next India-time day |
| `runner_busy` | waits 30 s and resends once; a second one fails the run | another call for that person is running (another caller, or a stuck job) |
| `runner_lost` | that keyword / profile ends `error`, the run goes on (not counted by the breaker) | check the runner machine (sleep, network) |
| `runner_outdated` | run fails "update the scraper0 checkout" | `git pull && uv sync` in the scraper0 checkout, restart `agent run` |
| `action_not_available` (404) | run fails "scraper0 has no locked version of <action>" | a scraper0 admin locks the action |
| `action_failed` / job `site_http_error`, `job_timeout`, `plan_failed`, … | page error on that keyword; the consecutive-error breaker counts it | usually transient; repeated ones trip the breaker (safety stop `rate_limited`) |
| `invalid_input` (422) | run fails "sales0 sent scraper0 an input it refused … report this" | a sales0 bug: report it with the log line |
| 401 / 403 | run fails "scraper0 refused SALES0_SCRAPER0_API_KEY" | create a new key in the scraper0 dashboard and update the setting |
| no answer / 5xx after retries | run fails "scraper0 at <host> did not answer" | is scraper0 running at `SALES0_SCRAPER0_BASE_URL`? |

Log lines `scraper0_call` carry the method, path, action, status, code, job id, latency and `api_key_present`; never
the key, the email or post text.

## 9. Known contract gaps (reported to the scraper0 owner)

Listed in `spec/capabilities/scraper0-backend.md` → "Contract gaps". In short:

1. (Closed 2026-12-28) A submit carries an `Idempotency-Key`: one whose answer was lost is sent again and finds its job.
2. `GET /v1/runners` does not show the runner's plan level, so `runner_outdated` is learnt only when a job is refused.
3. The 429 body shape (`limit`, `retry_after_s`, `cooldown_kind` inside `error`) is assumed; `Retry-After` is the
   fallback.
4. `error_code` is missing from the documented `Job` shape.
5. 401 / 403 are not in the reaction tables (sales0 treats them as a configuration error).
6. `safety.url` may be absent (fallback: the error evidence URL, then `https://www.linkedin.com/`).
7. `posted_date` is computed in Asia/Kolkata; a different `SALES0_TIMEZONE` can date a post near midnight a day off.
8. No layout sample on drift, so scraper0 keywords store no layout sample.
9. The contract's one-call example uses the pass query as `keyword`; sales0 uses the keyword row's phrase.
10. A successful `agent login` clears scraper0's pause early; sales0 learns it only from **Check scraper0**, and keeps
    its own logout cool-down regardless.
