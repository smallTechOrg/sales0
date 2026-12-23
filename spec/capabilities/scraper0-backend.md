# Capability: scraper0 as a second LinkedIn read backend (SMA-187 Phase 4)

**Phase:** scraper0 backend (SMA-187 Phase 4) · binding contract: `web-scraper/spec/sales0-integration.md` (read only,
never edited from here) with the sections it cites in `web-scraper/spec/local-runner.md` (P3.1 inputs, P3.2 FeedResult,
P3.5 safety codes, P3.7 long calls) and `web-scraper/spec/api-v2.md` (error body) · HOW: `architecture.md` →
`## scraper0 backend (SMA-187 Phase 4)` · schema: `data.md` → `## scraper0 backend (q44)` · routes: `api.md` →
`## scraper0 backend` · plan: `roadmap.md` → *Phase scraper0 backend (SMA-187 Phase 4)*.

## What It Does
A LinkedIn account can be switched, in Setup, from "read with sales0's own browser" (today, the default) to "read
through scraper0", so keyword discovery, prospect watch and the company page for research run on the person's own
scraper0 local runner, while sales0 keeps everything that is data (pass planning, dedupe, AI triage, caps, cool-downs).

## Why
sales0 drives its own Chrome (in-process locally, or the laptop `sales0 worker` when hosted). scraper0 now runs the same
locked, paced, safety-checked LinkedIn reads on the person's machine and serves them over HTTP. Making it a second
backend, selected per account, lets the team move off the laptop worker one account at a time; later the old worker is
deprecated and switching is only a Setup change, never a rewrite.

## Inputs
| Input | Type | Source | Required |
|---|---|---|---|
| `SALES0_SCRAPER0_BASE_URL` | https URL (http only for a loopback host) | env | to offer the scraper0 backend |
| `SALES0_SCRAPER0_API_KEY` | secret (`s0k_…`, a scraper0 tenant API key) | env / Secret Manager | to offer the scraper0 backend |
| the other `SALES0_SCRAPER0_*` settings | numbers / secret | env | no (defaults in `architecture.md`) |
| Read backend of an account | `browser` \| `scraper0` | Setup → LinkedIn accounts | default `browser` |
| scraper0 email of an account (`run_as`) | email | Setup → LinkedIn accounts | when the owner has no email, or it differs |
| Keywords, tracked profiles, the prospect's LinkedIn company URL | as today | existing pages | as today |

## Outputs
| Output | Type | Destination |
|---|---|---|
| Scanned posts, enquiries, triage verdicts, permalinks | the same rows as a browser run | `seen_posts`, `enquiries`, `llm_calls`, … (unchanged) |
| Run, keyword and profile log rows | `scrape_runs` / `scrape_run_keywords` / `watch_runs` | Runs page (unchanged look; the step text names scraper0) |
| Page loads used | int per run / task | `scrape_runs.page_loads`, `worker_tasks.page_loads` (feed the daily page-load cap) |
| Company page text | ≤ 20,000 chars | `worker_tasks` (kind `company_page`, as today) |
| scraper0's own pause of the account | datetime | `linkedin_accounts.scraper0_cooldown_until` (refuses runs and tasks until then) |
| Runner status | online/offline, signed in, page loads today / cap, pause | Setup → LinkedIn accounts → **Check scraper0** (not stored, except the pause) |

## External Calls
| System | Operation | On Failure |
|---|---|---|
| scraper0 `GET /v1/runners` | before every run / task and on **Check scraper0**: the account's runner online, signed in to LinkedIn, not paused | run refused or ended with the fix named (table below) |
| scraper0 `POST /v2/sites/linkedin-com/actions/{search_posts\|recent_activity\|company_page_text}/read` (`timeout_s` 0) | one discovery pass / one profile's activity page / one company page | the contract's `/v2` reaction table, below |
| scraper0 `GET /v1/jobs/{id}` | follow a queued call every `SALES0_SCRAPER0_POLL_S` | the contract's polled-job table, below |
| scraper0 `POST /v1/jobs/{id}/cancel` | ONLY when an admin presses **Stop** on a run whose call is in flight | the job still ends; nothing else is affected |
| `lnkd.in` (one cookie-less HEAD from the sales0 server, existing `permalink.resolve_short_link`) | resolve a copied short link of a post discovery wants a permalink for | the post keeps its profile / search link (a miss, as today) |
| router0 (Haiku) | triage, unchanged | unchanged |

sales0 never writes to LinkedIn: only the three read actions above are ever submitted, and nothing in this capability
may add a write action, a post, a connect or a message.

## Behaviour per read

### Keyword discovery (`search_posts`)
- sales0 plans the passes exactly as today (`variants.plan_passes`: date filters, sort, quoted / hashtag / suffix
  variants, `SALES0_SCRAPE_MAX_PASSES_PER_KEYWORD`) and sends **one `search_posts` call per pass**: the pass's query,
  date filter, sort (`latest` → `date_posted`), and its caps (posts, scrolls, "see more" clicks, permalink menu
  operations: mapping in `architecture.md`).
- Passes of one keyword are merged by `source_ref` **and by the card's component key** (`ck:<KEY>` ref or
  `raw_card.component_key`), first sighting wins, up to the keyword's post cap: scraper0 reports one card as
  `urn:li:activity:N` in a pass that copied its permalink and as `ck:<KEY>` in a later pass that did not (the permalink
  budget falls 15, 3, 0), so a `source_ref`-only merge counted it twice ("scanned 18 · already seen 6" for 12 posts).
  A later sighting adds only what the kept post lacked (its URN, its post permalink, missing `raw_card` keys) and is
  never counted as new (contract gap 11); scrolls, "see
  more" clicks, page loads, permalink attempts / hits, parse errors and field misses are summed; the keyword's stop
  reason is computed as today (`cap`, `no_growth`, `max_scrolls`, `no_results`, `drift`, `page_budget`; scraper0's
  `deadline` reads as `max_scrolls`).
- The next pass is sent only while the keyword's cap is not reached, no layout drift was seen, and the daily
  page-load budget allows it, exactly as the browser scan decides.
- Then everything is today's pipeline: dedupe in `seen_posts`, AI triage of the unseen posts only, per-keyword yield,
  keyword pauses (20–60 s), the per-run / per-day caps, the consecutive-error breaker, the run summary.
- **Permalinks.** scraper0 already copies post links in the same call for the first posts without a URN. A copied
  `lnkd.in` short link is resolved by sales0, and only for the posts discovery asks a link for (newly genuine posts and
  stored enquiries without a post link), as Phase 1.4 does for the browser.
- **Partial posts are kept.** A pass stopped by a LinkedIn safety page, a page budget, a cancel or a page error returns
  the posts it had read; they are saved and triaged like any others before the stop is handled.

### Prospect watch (`recent_activity`)
- One call per tracked profile (`profile` = `in/<handle>`, `company` = `company/<slug>`, sales0's stored slug as is),
  at most `min(SALES0_WATCH_MAX_POSTS_PER_PROFILE, 15)` posts, never a menu. sales0 keeps applying `own_posts` (posts
  by the profile only), the visit / post / page caps, the profile pause, the breaker and the hits, unchanged.
- Hosted mode gains prospect watch for scraper0 accounts (today it is refused with `hosted_mode`); a browser account
  stays refused when hosted.

### Company page for research (`company_page_text`)
- **Research** on a prospect whose company has a LinkedIn page queues the one `company_page` task as today; when the
  account reads through scraper0 the call is submitted at once (not handed to the laptop worker). The prospect page's
  "LinkedIn page:" line shows "being read through scraper0", and each view of the page (and the tick) follows the job;
  the fetched text is used on the next **Research** / **Refresh summary** press, as today.
- Hand-out gates are today's (no run in progress on the account, not disabled, no cool-down, daily page-load cap,
  `SALES0_COMPANY_PAGE_MAX_PER_DAY`), plus scraper0's own pause.
- **One call in flight per account.** A queued task's step first takes the account's submit slot with ONE
  conditional `UPDATE` (the task gets `worker_name = 'scraper0:submitting'` only while no other scraper0 company-page
  task of the account is `claimed` or holds the slot under a live lease, and no run is `running`; the account row is
  locked first where the engine supports `FOR UPDATE`). A second task waits `queued` ("waits for the current read")
  and is submitted on a later step. A step that dies holding the slot frees it when its lease ends.
  The run claim uses the SAME clause (`linkedin_page.in_flight_clause(account_id, now)`; read with
  `linkedin_page.scraper0_call_in_flight(db, account_id, now)`): a run of the account is not claimed while a task is
  `claimed` or holds the slot under a live lease. The slot, the laptop's claim and the driver's claim all take one
  global claim lock first (PostgreSQL `pg_advisory_xact_lock`; SQLite serialises writers).
- **Steps.** Each step is bounded by a deadline (default now + `SALES0_SCRAPER0_STEP_BUDGET_S`, 20 s); every scraper0
  request of it (`GET /v1/runners`, the submit, `GET /v1/jobs/{id}`) carries that deadline, so the client's per-request
  timeout and retries never pass it. A queued task sends nothing with less than 2 s left (before the pre-flight and
  again before the submit) and stays queued for the next step. The step's lease is `max(SALES0_SCRAPER0_POLL_S, the
  step's time budget + 10 s)`, where the budget is the larger of `SALES0_SCRAPER0_STEP_BUDGET_S` and the time left
  to the caller's deadline, so no other request or instance can step the task while its request is in flight.
- **Submit answers.** 202 / 200 hand the task out (`claimed`, `claimed_at` = now, 1 page load until scraper0 reports
  its count). Any other answer to the `timeout_s: 0` submit is a refusal with no job (contract), so the task is never
  handed out: `claimed_at` stays NULL (it does not count against `SALES0_COMPANY_PAGE_MAX_PER_DAY`) and only page
  loads scraper0 reports explicitly in `usage` are counted (0 otherwise). 429 `interval` waits `retry_after_s` and
  sends the same call again at most 5 times; the 6th refusal fails the task "scraper0 kept refusing calls less than
  20 s apart - gave up after 5 retries; press Research again later". The first `runner_busy` waits 30 s, the second
  fails the task.
- **Cool-down.** scraper0's pause, seen at the pre-flight (`pacing.cooldown`) or as a 429 `cooldown`, is stored on the
  account and fails the task with outcome `refused` (the task outcome sales0's own cool-down uses; the eligibility
  code is `safety_cooldown`), "scraper0 is pausing <email>'s LinkedIn reads until HH:MM (<kind>)". Later tasks are
  refused by the cool-down gate before any request.
- **Logged out.** `runner_session_missing` (pre-flight session not `ok`, a 503 at submit, or a polled job) marks the
  account `not_connected` and `runner_needs_login` is a `logout` safety stop; both messages name the scraper0 fix
  ("press Sign in in the scraper0 runner app on <email>'s machine"), never the laptop's Connect LinkedIn.

> **Assumed:** the 2 s minimum left before a request and the lease formula above (the spec names only the 20 s step
> budget); the run driver's lease uses the same 10 s slack.

### Where the reads are driven
- **Local mode:** the existing background job thread runs the run, with a scraper0 reader in place of the browser.
- **Hosted mode:** no run can live in the process, but scraper0 calls are asynchronous jobs, so the hosted app drives
  a scraper0 run itself in short steps (claim the queued run, submit the next pass, follow the job, upload a batch of
  posts for dedupe + triage, finish the keyword, pause, complete). Each step does one bounded unit of work (≤
  `SALES0_SCRAPER0_STEP_BUDGET_S`, 20 s) and keeps its state in the database, so any instance or request can continue
  it. Steps are triggered by the Runs page while it is open (every `SALES0_SCRAPER0_POLL_S`) and by an authenticated
  tick endpoint an external scheduler can call (configuring that scheduler is infra work and out of scope).
- The laptop worker never claims a run, watch run or company-page task of a scraper0 account; its own path is
  unchanged.

## Errors and how sales0 reacts

The meaning of every code is the contract's; this table only names the sales0 outcome. "Run fails" = the run ends
`failed` with the message shown, remaining keywords / profiles `skipped`, no cool-down, posts already saved kept.

| Contract row (`/v2` answer or polled `status`/`error_code`) | sales0 outcome |
|---|---|
| 200 / `succeeded` | build the pass / profile / page result (P3.2 mapping) |
| 202 / `queued`, `running` | follow the job |
| 429 `runner_rate_limited` `limit: "interval"` | wait `retry_after_s` (else the `Retry-After` header, else 20 s) and send the same call again; not an error (at most 5 times per call, then a keyword error) |
| 429 `runner_rate_limited` with a missing or unknown `limit` | **page error** (the keyword / profile ends `error`, counted by the breaker); never waited out as an interval (the contract's `limit` values are stable) |
| 429 `limit: "page_loads"` / `"daily"`; polled `failed`/`page_budget` | the keyword ends with stop reason `page_budget` (partial posts kept), then the run ends like sales0's own daily page-load cap ("Daily page-load limit reached", run `succeeded`, remaining keywords skipped) |
| 429 `limit: "cooldown"` (`cooldown_kind`) | the pause is stored on the account (`now + retry_after_s`; without `retry_after_s`: `now + safety.retry_after_s`, else `safety.cooldown_until`, else `now +` the `Retry-After` header; with none of them no end is stored and the message says "until later"); run fails "scraper0 is pausing <email>'s LinkedIn reads until HH:MM (<kind>)"; Run now, the scheduler and company-page tasks are refused with `safety_cooldown` until then |
| 503 / polled `site_rate_limited`, `site_captcha`, `site_checkpoint` | **safety stop** (`rate_limited` / `captcha` / `checkpoint`): partial posts saved and triaged first, the run ends `aborted` with that `abort_reason`, account `needs_attention`, sales0's own cool-down (60 / 15 min) starts; scraper0's `cooldown_until` is stored too (the later of the two applies) |
| 503 / polled `runner_needs_login` | safety stop `logout` (as above); the message says "press Sign in in the scraper0 runner app on <email>'s machine" |
| 503 / polled `runner_session_missing` | **not logged in**: run fails, account `not_connected`, no cool-down; same login instruction |
| 503 / polled `runner_offline` | run fails "<email>'s scraper0 runner is offline — open the scraper0 runner app on that machine" |
| 503 / polled `runner_busy` | wait 30 s and send the same call once more; a second `runner_busy` fails the run "another scraper0 call for <email> is still running" |
| 503 / polled `runner_lost` | the keyword (or profile) ends `error` "scraper0 runner stopped answering mid-call — retry later"; NOT counted by the consecutive-error breaker; the run goes on |
| 503 / polled `runner_outdated` | run fails "the scraper0 runner app on <email>'s machine is too old for this: keep it open so it updates itself" |
| 404 `runner_not_found` | run fails "no scraper0 runner is paired for <email> in this workspace — pair the scraper0 runner app, or fix the scraper0 email in Setup" |
| 404 `action_not_available` | run fails "scraper0 has no locked version of <action> — ask a scraper0 admin to lock it" |
| 422 `action_failed` (any `reason` other than `cancelled`); polled `failed` with any other code (`site_http_error`, `job_timeout`, `plan_failed`, `off_site_redirect`, `url_blocked`, `result_too_large`, `invalid_result`, unknown) | **page error**: the keyword / profile ends `error` "Page error: <message>" (partial posts kept; a "Page error:" already at the start of scraper0's message is dropped, so the prefix is never doubled); counted by the consecutive-error breaker (`SALES0_SCRAPE_MAX_CONSECUTIVE_ERRORS` in a row → safety stop `rate_limited`, as the browser does) |
| 422 `action_failed` `reason: "cancelled"`; polled `cancelled`, or `error_code` `cancelled` whatever the status | **cancelled**: partial posts kept, no error counted; the run ends as an admin Stop ("Stopped by an admin.", `aborted`, no cool-down) |
| 422 `invalid_input` | a sales0 bug: logged at ERROR with the field name; run fails "sales0 sent scraper0 an input it refused (<message>) — report this" |
| 401 / 403 (key missing, wrong, revoked or not allowed) | run fails "scraper0 refused SALES0_SCRAPER0_API_KEY" |
| network error / timeout / 5xx without a scraper0 error code, after retries; any other error answer (4xx / 5xx, not 401 / 403) without a scraper0 `error.code` | **scraper0 unreachable** (run-level, never one keyword's page error): run fails "scraper0 at <host> did not answer" ("… (HTTP <status>)" for an answer without a code; posts already saved kept). Exception: a poll of a job in flight (`GET /v1/jobs/{id}`) is retried up to 3 times — the job may still finish on the runner, so the job is kept and polled again after `SALES0_SCRAPER0_POLL_S`; the 3rd poll in a row that scraper0 does not answer ends the run with this message (the count is kept in the run state and reset by any answered poll) |
| any code not listed | page error (contract: "any code not listed … is a ScrapeError") |

The same table applies to a company-page task, whose outcomes are the existing task outcomes: done / safety stop
(account `needs_attention` + cool-down) / not logged in (`not_connected`) / page error / "could not open" with the
message above. `usage`, `partial`, `safety`, `safety.cooldown_until` and `data.result` are each read as "absent or
null" (the contract's rule): a missing value never raises.

**Pre-flight (`GET /v1/runners`).** Before a run or task starts reading: no runner for the email → `runner_not_found`
row; not `online` → `runner_offline` row; `sessions.linkedin-com.state` not `ok` → `runner_session_missing` row;
`pacing.linkedin-com.cooldown` set → `cooldown` row (pause stored); `page_loads_today >= page_loads_cap` → the
`page_loads` row before any keyword is searched.

## Limits: who enforces what
- sales0 keeps every cap it has (runs / day, keywords / run, posts / day and / keyword, profile visits / day, company
  pages / day, keyword and profile pauses) and its own page-load budget (`SALES0_SCRAPE_MAX_PAGELOADS_PER_DAY`),
  counting the `usage.page_loads` scraper0 reports for every call (1 when the runner reported a failure without usage;
  0 when the server recorded the failure with no result).
- scraper0 is the outer fence: per person, across all callers, ≥ 20 s between calls, 2,000 page loads a day, its pace
  inside a call and its cool-downs. sales0 never tries to get around a refusal.
- One scraper0 call in flight per account: a run and a company-page task of the same account never overlap, and only
  one run is active at a time (today's rule).

## Settings and UI (Setup → LinkedIn accounts; existing card style)
- Each account row gains **Reads through**: `This app's browser` (default) | `scraper0 runner`, and, for scraper0, a
  **scraper0 email** field (placeholder: the owner's email) with **Save**. The choice is offered only when
  `SALES0_SCRAPER0_BASE_URL` and `SALES0_SCRAPER0_API_KEY` are set; otherwise the row shows the muted note "scraper0 not
  configured (SALES0_SCRAPER0_BASE_URL, SALES0_SCRAPER0_API_KEY)".
- A scraper0 row hides Connect, Re-check and cookie paste (they are browser actions) and shows **Check scraper0**,
  which renders one status line from `GET /v1/runners`: "Runner '<name>' online · LinkedIn signed in · 123 / 2000 page
  loads today" or "… paused until 14:05 (captcha)" or the fix for offline / signed out / not paired. A green check marks
  the account connected; signed out marks it not connected; a pause is stored.
- Switching back to `This app's browser` uses the stored Chrome profile / cookie again: nothing is erased by a switch.
- Never stuck on scraper0: a row whose `read_backend` is `scraper0` while scraper0 is not configured (the settings were
  removed after the switch) still shows the not-configured note plus **Switch back to this app's browser** (posts the
  same Reads-through route with `browser`; the server never needs scraper0 config to switch to the browser). Switching
  TO scraper0 stays unavailable then (no Reads-through select; a hand-made POST is refused `scraper0_not_configured`
  409).
- `POST /setup/linkedin/cookie` naming a scraper0 account's `account_id` is refused `account_reads_through_scraper0`
  409 before anything is stored (no cookie written, no check started).
- Runs page, hosted, while a scraper0 run is active: "Reading through scraper0 for <email>. This page keeps the run
  going while it is open." and the step poller. The API key is never shown anywhere.

## Business Rules
- Default is today's behaviour: every existing and new account reads with the browser until an admin switches it.
- `run_as` = the account's scraper0 email when set, else the owner member's email; with neither, the account cannot
  read through scraper0 (Save refuses, a run fails with "set the scraper0 email in Setup").
- An admin-only change (`require_admin`), like every other account action.
- Never more than one call in flight per `run_as`; `POST /v1/jobs/{id}/cancel` is sent only for sales0's own job, only
  on an admin **Stop**.
- The API key is a secret: never logged, rendered, returned by an endpoint or put in an error message. `run_as`
  (an email) is not logged either; log lines carry `linkedin_account_id`.
- Local mode: a scraper0 account does not need a connected sales0 browser; its readiness is the pre-flight.
- Posts read through scraper0 are stored exactly like browser-read posts (same tables, same dedupe identity), so an
  account can switch back and forth without duplicates.

> **Assumed:** the account mapping is a new column `linkedin_accounts.read_backend` (`browser` | `scraper0`) plus
> `scraper0_run_as`, NOT a new value of `linkedin_accounts.backend` as the contract's Phase 4 note proposes. `backend`
> is the browser's session store (`folder` | `db`), a different axis, and widening its CHECK would rebuild the
> FK-referenced `linkedin_accounts` table under SQLite (`architecture.md` → Migrations). The contract's intent (a
> per-account backend choice plus the person's scraper0 email) is kept.
> **Assumed:** `run_as` defaults to the owner member's email (team members sign in with Google through Zer0, and
> scraper0 accounts are the same Google identities); the explicit field overrides it.
> **Assumed:** mid-run "the account cannot be served" answers (offline, outdated, not paired, action not locked,
> paused, key refused, scraper0 unreachable, `invalid_input`) end the whole run `failed` with the fix named, rather than
> failing one keyword after another: every later call would get the same answer.
> **Assumed:** short links are resolved only for the posts discovery wants a permalink for (after triage), never for
> every card, to keep the anonymous HEADs few; a short link that does not resolve is a miss, as today.
> **Assumed:** permalink menu operations per keyword stay capped by `SALES0_SCRAPE_PERMALINK_MAX_PER_KEYWORD` across
> all its passes (each pass gets what earlier passes left).
> **Assumed:** a hosted scraper0 run advances only while someone has the Runs page open or a scheduler calls the tick
> endpoint; a run with no step for `SALES0_SCRAPER0_STALE_S` (30 min) is ended "nobody kept it going" (no cool-down),
> like a lost laptop worker. The in-flight scraper0 job is left to finish on its own (it is not a user Stop).
> **Assumed:** no new local Stop: local runs still have none; the hosted **Stop** cancels the in-flight scraper0 job.
> **Assumed:** the header status light and the hosted laptop-worker card are unchanged in this phase (they describe
> the laptop worker); the Setup row and the Runs panel say when scraper0 is used.

## Edge Cases
- Account switched to scraper0 while a browser run is running: the running run finishes on the browser; the next run
  uses scraper0 (the backend is read when a run starts).
- The default account is scraper0 and a laptop worker is also online: the worker never sees its runs or tasks.
- Two browser tabs / instances stepping the same hosted run at once: only one gets the step (lease); the other sees
  "busy" and returns.
- The hosted app is redeployed mid-call: the next step polls the same job id and carries on.
- A Stop while a call is in flight: the cancel is sent once; the job ends `cancelled` with its partial posts, which are
  saved and triaged; the run ends "Stopped by an admin."
- A pass returns posts already merged from an earlier pass: they count once (first sighting wins), as in the browser.
- A later pass asks for more than 80 posts (cap plus posts already merged): it is capped at 80 (scraper0's maximum).
- `posted_date` absent or not an ISO date: the post has no date (as the browser's unparsed relative time).
- A FeedResult post without `source_ref`: dropped and counted in the keyword's parse errors.
- A company slug sales0 stores with a trailing path or Unicode: passed as stored; scraper0's `invalid_input` for it is
  the bug row (logged), not retried.
- scraper0's pause ends earlier than sales0's own cool-down after a safety stop: sales0's longer cool-down applies.
- The account's owner leaves the team and no scraper0 email is set: the account cannot read through scraper0 until an
  admin sets the email.

## Success Criteria
- [ ] With every account on `browser`, every existing unit and integration test passes unchanged and no scraper0 call
      is made (the fake transport records zero requests).
- [ ] A local discovery run on a scraper0 account against a fake scraper0 sends one `search_posts` call per planned
      pass with the mapped inputs (`sort: "date_posted"` for `latest`, `max_posts ≤ 80`), merges by `source_ref`, sums
      `scrolls` / `expanded` / `page_loads`, and stores the same `seen_posts`, enquiries and counters as the same posts
      read by the browser.
- [ ] Every row of BOTH contract reaction tables (and the pre-flight, 401/403, transport and unknown-code rows) has a
      test asserting the sales0 outcome above, including `usage`, `partial` and `safety` both absent and null, and
      `data.result` null.
- [ ] A safety stop with `partial.output.posts` saves and triages those posts, ends the run `aborted` with the kind,
      and stores `cooldown_until` on the account; `run_eligibility` is `safety_cooldown` until the later of the two.
- [ ] A polled `page_budget` ends the keyword with stop reason `page_budget` and the run with "Daily page-load limit
      reached", keeping the partial posts.
- [ ] A `deadline` stop reason is stored as `max_scrolls`.
- [ ] An `lnkd.in` `raw_card.copied_url` of a post triaged genuine is resolved (injected resolver) and attached as the
      post's permalink; a non-genuine post's short link is never resolved.
- [ ] A hosted discovery run on a scraper0 account completes end to end through `advance` steps only (no thread, no
      laptop worker), each step returning in under `SALES0_SCRAPER0_STEP_BUDGET_S` with the fake's latencies, with the
      same final counters as the local run over the same fake answers.
- [ ] A hosted watch run on a scraper0 account completes through steps, publishing the same hits as the local watch.
- [ ] Hosted **Stop** during an in-flight call sends exactly one `POST /v1/jobs/{id}/cancel` for that job id and no
      other cancel is ever sent in the whole suite.
- [ ] The laptop worker's claim never returns a run, watch run or task of a scraper0 account.
- [ ] Research on a scraper0 account stores the company page text from `company_page_text` and counts its page loads.
- [ ] `SALES0_SCRAPER0_API_KEY` never appears in any log line, rendered page or error body during the suite (asserted
      on captured logs and responses with a sentinel key).
- [ ] Only `search_posts`, `recent_activity` and `company_page_text` are ever submitted (asserted on every recorded
      fake request).

## Tests (no network, no LinkedIn, no real scraper0)
All tests use a fake scraper0 built on an in-memory HTTP transport with recorded, synthetic answers (fictional people,
`*.example` hosts): `architecture.md` → *Fake scraper0*. They cover:
- **Mapping:** FeedResult → `ScrapedPost` (every Post field, `raw_card` kept including `copied_url` / `trimmed`,
  `posted_date` ISO / null / garbage), one pass → `KeywordScrapeResult`, `deadline` → `max_scrolls`, the multi-pass
  merge by `source_ref` with the cap, summed counters, `page_loads` from `usage` and the fallbacks, `company_page_text`
  → `CompanyPageText`, input building for each action (sort, clamps, `profile` vs `company`).
- **Reactions:** one parametrised case per row of the `/v2` table and per row of the polled-job table, each run with
  `usage` / `partial` / `safety` absent and again with them null, plus `data.result` null for the server-recorded
  failures; `Retry-After` header without `retry_after_s`; `runner_busy` twice; interval 429 five times.
- **Client:** retries and backoff on connection errors and 5xx without a code (GET), no retry of a POST that reached the
  server, 503 with a scraper0 code is an answer (never retried), per-request timeouts, the poll interval, the key in the
  header and never in a log line.
- **Local jobs:** discovery and watch runs on a scraper0 account (fake LLM oracle), partial posts on a stop, the
  breaker, the page budget, `BackendUnavailable` endings.
- **Hosted driver:** a full discovery and a full watch run through steps, lease contention, a redeploy (a new process
  continues from the state row), Stop with an in-flight job, stale end, the laptop claim filter.
- **Research:** a company-page task through scraper0 (done, safety stop, not logged in, offline, page error).
- **Web:** the Setup row (backend select, email, Check scraper0 states), the Runs panel poller, `POST /scraper0/advance`
  and `POST /api/scraper0/tick` auth (bearer, 404 when unset).
- **Live (manual only, never in the suite):** `uv run python -m sales0.cli scraper0-check --account <id> --keyword
  "<phrase>"` reads one pass on the real account through the real scraper0 (one page load) and prints counts only.

## Contract gaps
Found while specifying against `sales0-integration.md`; listed for the scraper0 owner, not worked around beyond what is
stated.
1. **No idempotency on a submit.** `POST /v2/…/read` has no idempotency key or client reference. If the answer to a
   submit is lost (connection reset after the request reached scraper0), sales0 cannot learn the job id: a resend
   creates a second job (refused `runner_busy` / interval 429 at best) and the first job's posts and page loads are
   orphaned. sales0 therefore never resends a submit that may have reached the server. Wanted: an `idempotency_key`
   (or `client_ref`) on lookup reads that returns the existing `job_id`, or a way to list a tenant's recent jobs for a
   `run_as` and action.
2. **Runner capability is not visible before a call.** `GET /v1/runners` shows `agent_version` but not the plan level
   the agent claims with, so `runner_outdated` is only learnt when a job is refused at claim. Wanted: `plan_level` (or
   a supported-actions list) on `Runner`, so Check scraper0 and the pre-flight can say "update the checkout" first.
3. **429 body fields.** The contract names `limit`, `retry_after_s` and `cooldown_kind` for `runner_rate_limited` in
   prose but does not show the body. sales0 reads them inside `error` (`{"error": {"code", "message", "limit",
   "retry_after_s", "cooldown_kind"?}}`, by analogy with the 503 body of P3.5) and falls back to the `Retry-After`
   header. Please confirm the shape.
4. **`error_code` on `GET /v1/jobs/{id}`.** The contract reads `data.error_code`; scraper0's `api.md` `Job` shape does
   not list it (only `local-runner.md` "Failure reasons" says it is returned). Please add it to the `Job` shape.
5. **401 / 403 are not in the reaction tables.** A missing, wrong or revoked API key (or a key without access) has no
   listed reaction; sales0 treats it as a configuration error (run fails, no retry). Please list the codes.
6. **`safety.url` may be absent.** The tables say `AccountSafetyStop(kind, safety.url)` but `safety` may be absent or
   null; sales0 falls back to `result.error.evidence.url`, then `https://www.linkedin.com/`. Please state the fallback.
7. **`posted_date` time zone is fixed.** P3.2 computes `posted_date` against the Asia/Kolkata date of the run; sales0's
   day is `SALES0_TIMEZONE` (default Asia/Kolkata, so equal by default). With another sales0 time zone a post near
   midnight can be dated a day off. Wanted: either a `tz` input or the run's reference date in the output.
8. **No layout sample on drift.** The browser scan keeps a cleaned copy of the result cards when a keyword ends with a
   layout warning (`KeywordScrapeResult.layout_sample`, q21). A FeedResult carries per-post `raw_card.outer_html` but
   nothing when 0 posts parsed (the drift case), so sales0's layout samples are empty for scraper0 keywords. Wanted: an
   optional, capped, redacted sample of unparsed cards in the FeedResult when `drift_warning` is true.
9. **The one-call example's `keyword`.** The contract's `KeywordScrapeResult(keyword=out["keywords"], …)` uses the
   pass's query, which for a variant pass is not the phrase (`"\"ai trainer\""`, `#aitrainer`). sales0 sets `keyword`
   to the phrase of the keyword row; the query of each pass stays in the posts' `search_url`. A clarification, not a
   change request.
10. **A login clears scraper0's pause early, sales0 cannot see it.** After `runner_needs_login`, scraper0 pauses "5 min,
    or until `agent login` succeeds", but sales0 learns the early clear only from `GET /v1/runners` (`pacing.cooldown`
    null). sales0 keeps its own logout cool-down (`SALES0_SAFETY_COOLDOWN_CHECKPOINT_MIN`) regardless, and a **Check
    scraper0** that shows no pause clears only the stored scraper0 pause, never sales0's own.
11. **`source_ref` is not stable across calls.** The same card is `urn:li:activity:N` in a call that copied its
    permalink and `ck:<component_key>` in one that did not (`max_permalinks` lower or spent), so the contract's "merge
    passes by `source_ref`" counts it twice. sales0 also merges on `raw_card.component_key` and keeps the URN /
    permalink from whichever sighting has it. Wanted: the URN whenever the card shows one regardless of the permalink
    budget, or a stable card id (the component key) as a documented Post field.
