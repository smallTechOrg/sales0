# sales0 — HTTP Contract (Phase 1 + 1.1)

Single origin: `http://127.0.0.1:8765`. Pages are server-rendered HTML. Partials are HTML fragments for htmx: a request is treated as htmx when it carries the `HX-Request: true` header. JSON endpoints live under `/api/` and use the envelope from `architecture.md` → Conventions. Forms are `application/x-www-form-urlencoded`. Every mutating form route accepts htmx and returns a fragment. Without htmx it redirects 303 back to the page.

## Pages

| Method | Path | Owner slice | Returns |
|---|---|---|---|
| GET | `/` | E | 303 → `/inbox` |
| GET | `/inbox?tab=review\|accepted\|discarded&q=&page=` | H | Review inbox page (default tab `review`) |
| GET | `/runs` | G | Run now panel + active run progress + history |
| GET | `/runs/{run_id}` | G | Run detail (per-keyword log, totals, cost) |
| GET | `/setup` | F | LinkedIn connection card, Keywords card, Offerings card, Safety caps (read-only) |
| GET | `/pipeline`, `/contacts`, `/competitors`, `/import`, `/sync`, `/login` | Phase 2 | Real pages (no longer stubs): see "Phase 2 routes" below |
| GET | `/outreach` | E | Stub "Coming in Phase 3" |
| GET | `/metrics` | E | Stub "Coming in Phase 4" |
| GET | `/whatsapp` | E | Stub "Coming in Phase 5" |
| GET | `/criteria` | feedback | Triage criteria + discard-reason breakdown (JSON: `{version, rules}`) |
| POST | `/criteria`, `/criteria/{id}`, `/criteria/{id}/active`, `/criteria/{id}/move` | feedback | Admin-only rule add / edit (text, kind) / enable-disable (`active`) / reorder (`direction=up\|down`); 303 + flash. Codes `criterion_invalid` 400, `criterion_exists` 409, `forbidden` 403. `/inbox/decide` also takes `custom_reason` and `save_rule` (admin) |

## Partials / actions

| Method | Path | Form fields | Effect | Fragment returned |
|---|---|---|---|---|
| POST | `/setup/keywords` | `text` | `add_keyword` | `#keyword-list` (re-rendered) + ok toast |
| POST | `/setup/keywords/{id}/delete` | — | `remove_keyword` (`hx-confirm`) | `#keyword-list` |
| POST | `/setup/keywords/{id}/toggle` | `active=true\|false` | `set_keyword_active` | keyword row |
| POST | `/setup/offerings` | `name`, `group_name`, `description` | `create_offering` | `#offering-list` |
| GET | `/setup/offerings/{id}/edit` | — | — | offering row in edit mode |
| POST | `/setup/offerings/{id}` | `name`, `group_name`, `description` | `update_offering` | `#offering-list` |
| POST | `/setup/offerings/{id}/delete` | — | `delete_offering` (`hx-confirm`; toast says "deleted" or "deactivated — still used by N enquiries") | `#offering-list` |
| POST | `/setup/offerings/merge/preview` (admin; SMA-139) | `offering_ids` (repeated, ≥ 2), `target` (`<id>` of a ticked offering or `new`), `new_name`, `new_group`, `new_description` | `merge_preview` (read-only) | `#offering-merge-confirm` |
| POST | `/setup/offerings/merge` (admin; SMA-139) | the same fields + `confirm=1` (else 400 `confirm_required`) | `merge_offerings` (one transaction) | `#offering-list` + toast; plain form 303 `/setup/offerings` + flash; JSON envelope with `MergeResult` |
| POST | `/setup/linkedin/connect` | — | `start_connect` | `#linkedin-card` (busy state, polling) |
| POST | `/setup/linkedin/connect/cancel` | — | `runner.cancel_connect()` | `#linkedin-card` |
| POST | `/setup/linkedin/check` | — | `start_check` | `#linkedin-card` |
| GET | `/setup/linkedin/status` | — | — | `#linkedin-card`. Includes `hx-trigger="every 1s"` only while busy. Also sends `HX-Trigger: session-changed` when the status changed, so the header light refreshes. |
| GET | `/setup/linkedin/accounts` | — | `linkedin_accounts.list_accounts` | `#linkedin-accounts` (Phase 5; polls every 2 s while a job is busy). |
| POST | `/setup/linkedin/accounts` | form `label` | `add_account` | `#linkedin-accounts` |
| POST | `/setup/linkedin/accounts/{id}/rename` | form `label` | `rename_account` | `#linkedin-accounts` |
| POST | `/setup/linkedin/accounts/{id}/disable` · `/enable` | — | `disable_account` · `enable_account` | `#linkedin-accounts`. Disabling the last enabled account → `last_account` (409). |
| POST | `/setup/linkedin/accounts/{id}/connect` · `/check` | — | `start_connect(db, id)` · `start_check(db, id)` | `#linkedin-accounts`. Connect on a db-backend account → `account_uses_cookie` (409); on a disabled one → `account_disabled` (409). |
| POST | `/setup/linkedin/cookie` | form `cookie`, `label`, optional `account_id` | `paste_cookie` then `start_check` | `#linkedin-accounts`. The cookie is never echoed back. Errors: `cookie_invalid` (400), `secret_key_required` (400, non-loopback host without `SALES0_SECRET_KEY`), `account_backend_mismatch` (409, folder account). |
| GET | `/_shell/status-light` | — | — | `#status-light` fragment (E). Refreshed on the `session-changed` event and every 5s while busy. |
| GET | `/_shell/banner` | — | — | `#alert-banner` fragment (E) |
| POST | `/runs` | — | `start_run` | `#run-panel` (progress, polling) |
| GET | `/runs/{id}/progress` | — | — | `#run-panel`. `hx-trigger="every 1s"` while queued or running. The final render shows the outcome + "Open inbox (N new)". |
| POST | `/inbox/decide` | `enquiry_ids` (repeated), `decision=accept\|discard`, `discard_reason` (opt), `tab`, `q`, `page` | `decide` | `#inbox-list` for the current tab + tab counts (`hx-swap-oob` on `#inbox-tabs`) + toast "Accepted 2" / "Discarded 3" |
| POST | `/inbox/{id}/fields` | `priority`, `offering_id` (each optional; an absent `offering_id` keeps it, `""`/`none` means "No match"; neither field → `field_invalid`) | `update_fields` (semantics in `architecture.md` → Contracts) | that card `#enquiry-{id}` |
| POST | `/inbox/{id}/retry` | — | `retry_triage` | that card |
| POST | `/inbox/retry-failed` | `q`, `category` | `triage_retry.retry_failed_enquiries` | To review list + tab counts oob + toast "AI triage retried: N done, M failed again." (failed + never-triaged enquiries, 25 per click; stops on a rejected key, the spend cap, or 3 failures in a row; `job_busy` toast during a run) |
| POST | `/setup/keywords/suggested` | — | `seed_suggested` (Phase 1.4) | `#keyword-list` + toast "Added N · M already present" |
| POST | `/setup/keywords/{id}/edit` | `text`, `group_name` (opt) | `update_keyword` | keyword row |
| GET | `/inbox?tab=skipped&state=discard\|failed&q=&page=` | — | `list_skipped` | Skipped-by-AI tab (full page, or `#inbox-list` for htmx) |
| POST | `/inbox/skipped/{id}/rescue` | — | `seen_posts.rescue(accept=False)` | row removed + toast "Moved to To review"; tab counts oob |
| POST | `/inbox/skipped/{id}/override` | — | `seen_posts.rescue(accept=True)` | row removed + toast "Accepted as Prospect · New (overrode AI)" |
| POST | `/inbox/skipped/{id}/retry` | — | `seen_posts.retry_triage` | that row |
| POST | `/inbox/skipped/retry-failed` | `q` | `triage_retry.retry_failed_posts` | Triage failed list + toast (failed posts whose text is still stored; same limits as `/inbox/retry-failed`) |

## Phase 2 routes

Conventions are the Phase 1 ones: forms are `application/x-www-form-urlencoded` (CSV upload: `multipart/form-data`), every mutating route accepts htmx (returns the updated fragment + toast; errors toasted) and plain forms (303 back with a flash), JSON callers (`Accept: application/json`) get the envelope. All routes except `/login`, `/logout`, `/api/health`, `/static/*` require a session when accounts are enabled (`capabilities/per-user-accounts.md`; open mode = no passwords anywhere). `Actor` = the logged-in member, or the member an admin chose to act as ("X as Y"). Owners: S4 = pipeline / contacts / competitors / import; S2 = sync; S3 = login.

**Pipeline** (`web/routes/pipeline.py`)
| Method | Path | Params / form fields | Effect | Returns |
|---|---|---|---|---|
| GET | `/pipeline` | `tab=enquiries\|prospects\|leads\|clients` (default enquiries; `view=companies` = prospects, `stage=prospect\|lead\|client\|closed` map to a tab), `layout=board\|list`, `sub` (sub-status), `closed=1`, `q`, `flag=repeat_poster\|competitor_mention\|no_follow_up`, `priority`, `category`, `characteristic`, `sort=priority`, `page`, `owner=<member id>|none` (Enquiries tab only; SMA-172) | `pipeline.summary/board/list_*` | page with the Due-today panel (`#due-today`) |
| GET | `/pipeline/prospects/{id}` · `/pipeline/leads/{id}` · `/pipeline/clients/{id}` | — | `get_prospect/get_lead/get_client` | detail page (timeline, notes, linked enquiries, contacts, outreach messages, replies, flags, follow-ups, sheet panel) |
| POST | `/pipeline/prospects` | `name`, `company`, `email`, `phone`, `linkedin_url`, `website`, `notes` | `create_manual` | 303 to the new prospect |
| POST | `/pipeline/prospects/{id}/stage` | `stage`, `note` | `move_stage` | prospect header + timeline fragments |
| POST | `/pipeline/prospects/{id}/response` | `note` | `record_response` ("Response received") | fragments |
| POST | `/pipeline/prospects/{id}/convert` | `stage` (default meeting_scheduled), `meeting_at` | `leads.convert` | `HX-Redirect` to the lead |
| POST | `/pipeline/prospects/{id}/close` · `/reopen` | `reason` | `close` / `reopen` | fragments |
| POST | `/pipeline/prospects/{id}/tracked` | `tracked=true\|false` | `set_tracked` | fragment |
| POST | `/pipeline/prospects/{id}/flag` | `kind=no_follow_up`, `on=true\|false` | `set_flag` / `clear_flag` | fragment |
| POST | `/pipeline/prospects/{id}/note` · `/leads/{id}/note` · `/clients/{id}/note` | `body` | `timeline.add_note` | `#timeline` fragment |
| POST | `/pipeline/prospects/{id}/followup` · `/leads/{id}/followup` | `due_on`, `note` | `followups.add_custom` | `#follow-ups` fragment |
| POST | `/pipeline/followups/{id}/done` · `/snooze` | `note` / `due_on` | `complete` / `snooze` | `#due-today` + `#follow-ups` (oob) |
| POST | `/pipeline/leads/{id}/stage` | `stage`, `proposal_sent_on`, `meeting_at`, `value_estimate`, `outcome_note` | `leads.move_stage` | lead header + timeline |
| POST | `/pipeline/clients` | `name`, `company`, `started_on`, `notes` | `create_legacy` | 303 to the client |
| POST | `/pipeline/clients/{id}` | `name`, `notes`, `status` | `update_client` | client header |
| GET | `/outreach/compose?prospect_id=ID` | (existing route, extended) | pre-fills from the prospect | compose page; `POST /outreach/draft` accepts hidden `prospect_id`, `company_id` |

**Contacts** (`web/routes/contacts.py`)
| Method | Path | Params / form fields | Effect |
|---|---|---|---|
| GET | `/contacts` | `q`, `tag`, `company_id`, `page` | `list_contacts` (`#contact-list`, htmx-searchable) |
| GET | `/contacts/{id}` · `/contacts/duplicates` · `/companies/{id}` | — | detail pages (companies: read-only timeline of its prospects and enquiries) |
| POST | `/contacts` | `full_name`, `email`, `phone`, `linkedin_url`, `title`, `company` | `upsert` |
| POST | `/contacts/{id}` | `full_name`, `title`, `notes`, `company` | `update_contact` |
| POST | `/contacts/{id}/tags` · `/contacts/{id}/tags/{tag_id}/delete` | `name`, `category` | `add_tag` / `remove_tag` |
| POST | `/contacts/{id}/companies/{company_id}/role` (SMA-134) | `role` (`decision_maker`\|`hr_ld`\|`influencer`\|`other`\|blank), `role_other` (≤ 40) | `lifecycle.set_person_role` (303 `/contacts/{id}#contact-roles` + flash "Role saved."; JSON `{contact_id, company_id, role}`). It replaces the removed `POST /companies/{company_id}/people/{contact_id}/role` |
| POST | `/contacts/merge` | `keep_id`, `drop_id` | `merge` (`hx-confirm`) |
| GET | `/companies` | `q`, `characteristic`, `page` | `list_companies` (`#company-results`, htmx-searchable; JSON) |
| POST | `/companies/{id}` · `/companies/{id}/merge` (admin) | `name`, `website`, `linkedin_url`, `city`, `notes` · `drop_id` | `update_company` / `merge` |
| POST | `/contacts/{id}/emails` · `/emails/{eid}` · `/emails/{eid}/delete` · `/emails/{eid}/primary` (same for `/phones`) | `email` / `phone`, `primary`, `next` | add / change / remove / make primary (303 back to `next`) |
| POST | `/pipeline/{prospects,leads,clients}/{id}/characteristics` | `characteristic_ids` (the full set) | `characteristics.set_for` (fragment / 303) |
| POST | `/pipeline/prospects/{id}/contacts` | `full_name`, `email`, `phone`, `title`, `linkedin_url` | `prospects.add_contact` |
| POST | `/competitors/characteristic` · `/competitors/characteristic/{id}` (admin) | `name` · `name`, `active` | registry create / rename / on-off |
| POST | `/inbox/decide` (extra fields) | `characteristic_ids`, `as_client` | `prospects.apply_accept_choices` after an accept |
| POST | `/tracked/add` | `profile_url`, `name`, `note`, `next` | `tracked_profiles.add_by_url` (303 + flash; `/tracked/{id}/track|untrack` also take `next`) |

**Competitors & Groups** (`web/routes/registries.py`)
| Method | Path | Form fields | Effect |
|---|---|---|---|
| GET | `/competitors` | `show=removed` (optional) | both registries on one page (`#competitor-list`, `#group-list`) |
| POST | `/competitors/competitor` · `/competitors/competitor/{id}` · `/competitors/competitor/{id}/delete` | `name`, `website`, `approx_clients`, `client_names`, `contact`, `email`, `notes`, `active` | create / update / delete (`sheet_owned` 409 for sheet-fed rows) |
| GET | `/competitors/competitor/{id}` | — | competitor detail with linked enquiries/clients |
| POST | `/competitors/competitor/{id}/link` | `entity_type=enquiry\|client`, `entity_id` | `link_competitor` |
| POST | `/competitors/group` · `/competitors/group/{id}` · `/competitors/group/{id}/delete` | `name`, `platform`, `link`, `details`, `notes`, `active` | create / update / delete |

**Import** (`web/routes/importer.py`)
| Method | Path | Form fields | Effect |
|---|---|---|---|
| GET | `/import` | — | two cards: Paste a post, Import a CSV; recent batches |
| POST | `/import/csv` | file `file`, `kind` | `import_csv` → 303 `/import/batches/{id}` |
| GET | `/import/batches/{id}` | — | batch summary with per-row errors |
| POST | `/import/paste` | `text`, `link`, `author`, `author_profile_url` | `paste_post` → 303 `/inbox?tab=review` (toast with the verdict) |

**Sync** (`web/routes/sync.py`)
| Method | Path | Effect |
|---|---|---|
| GET | `/sync` | status panel + per-tab table + Sync now |
| POST | `/sync/run` | `trigger_now()`; htmx returns the status panel (polls); `409 job_busy`-style toast "A sync is already running" |
| GET | `/sync/status` | `#sync-status` fragment (`hx-trigger="every 2s"` only while running) |

**Login and accounts** (`web/routes/auth.py`, `web/routes/users.py`; Phase 5 - `capabilities/per-user-accounts.md`)
| Method | Path | Form | Effect |
|---|---|---|---|
| GET | `/login` | `next` (query) | login page: only **Sign in with Google** (`#zer0-signin`, links to `/auth/zer0/start?next=...`); 303 `/app` in open mode; 303 to `next` when already logged in. There is no `POST /login` (405) |
| POST | `/logout` | - | deletes the server-side session, clears the cookie, 303 `/login` |
| GET | `/auth/zer0/start` | `next` (query) | the only login (404 in local open mode): state/nonce/PKCE in an encrypted cookie, 303 to Zer0's authorize endpoint (`docs/zer0-identity.md`) with `prompt=select_account`, so Google always shows its account chooser (SMA-229) |
| GET | `/auth/zer0/callback` | `code`, `state` (or `error`) | checks state, exchanges the code, verifies the ID token (nonce, tenant, roles), maps to a member by e-mail (created on first sign-in), starts the session, 303 `next`; failures re-render the login page (400 state/nonce/token, 403 no role / other tenant / deactivated, 409 e-mail linked to another Zer0 user, 502 code exchange) |
| GET | `/account` | - | My account (name, role; sign-in and role come from Zer0) |
| GET | `/users` | - | **admin only** (403 otherwise; in open mode the acting member must be admin). Members table, add form |
| POST | `/users` | `name`, `email`, `role` | add a member ahead of their first Zer0 sign-in (matched by e-mail then), 303 `/users` with a flash; `member_exists` 409, `member_invalid` 400 |
| POST | `/users/{id}/role` | `role` | change role; `last_admin` 409 for the only active admin |
| POST | `/users/{id}/active` | `active` = `0`/`1` | deactivate (revokes sessions) / reactivate; `last_admin` / `self_lockout` 409 |

**AI provider settings** (`web/routes/ai_settings.py`, `services/ai_settings.py`; SMA-48)

| Method | Path | Form | Behaviour |
|---|---|---|---|
| GET | `/settings/ai` | - | **admin only**. The provider in use (Anthropic from the server settings, or an OpenAI-compatible endpoint), and the form (`#ai-settings-form`) |
| POST | `/settings/ai` | `provider` (`anthropic`/`openai`), `base_url`, `model`, `research_model`, `api_key` (empty = keep), `clear_key`, `price_in`, `price_out` | save the single `ai_provider_config` row (key Fernet-encrypted, never shown again); used at once here and within 30 s on other instances; `invalid_ai_settings` 422; `ai_settings_managed` 409 while the deployment sets the provider (`SALES0_LLM_BASE_URL` + `SALES0_LLM_API_KEY`: the page then shows it read-only, `#ai-managed`) |
| POST | `/settings/ai/test` | same as above | on the submitted values, saved or not: "Reply with OK" + one forced function call; result in `#ai-test-result`; saves nothing and leaves the app's AI status alone |
| POST | `/team/acting` | `member_id`, `next` | admin (or open mode) only: act as another member; others 403 |
The Team page's `POST /team/members` and `/team/members/{id}/active` also require the REAL user to be an admin. Open paths: `/login`, `/logout`, `/api/health`, `/static/*`, `/auth/zer0/start`, `/auth/zer0/callback` (+ `/__fixtures/*` in fixture mode). A session started with the Zer0 role `viewer` is read-only: every POST/PUT/PATCH/DELETE to a gated path answers `403 read_only`. There is no password login: sessions from the removed password form are not honoured.

## JSON

| Method | Path | Response `data` |
|---|---|---|
| GET | `/api/health` | `{"status":"ok","db_revision":"<rev>","linkedin_mode":"live\|fixture","model":"<SALES0_LLM_MODEL>","api_key_present":true}` |
| GET | `/api/runs/{id}` | `RunDetailView` serialised (used by E2E for exact counter assertions). Served by `web/routes/runs.py` (G); unknown id → `not_found` 404. |
| GET | `/api/session` | `SessionStatusView` serialised. Served by `web/routes/setup.py` (F). Phase 1.1 adds `browser_label`, `browser_note` and `cooldown_until`. It never contains a cookie value. |
| GET | `/api/pipeline/summary` | Phase 2. `PipelineSummary` (counts per stage, due_today, overdue, clients). Served by `web/routes/pipeline.py`. |
| GET | `/api/prospects/{id}` | Phase 2. `ProspectDetail` serialised (E2E assertions). Unknown id → `not_found` 404. |
| GET | `/api/sync/status` | Phase 2. `{"enabled", "interval_min", "running", "next_run_at", "last_started_at", "last_finished_at", "last_status", "last_error", "tabs": [{"tab","kind","rows","added","updated","unchanged","removed","errors","warnings","fetch_error"}]}`. Counts only, never cell content. Served by `web/routes/sync.py`. |
| POST | `/logout` | HTML, see above. A JSON caller without a session gets `401 {"ok": false, "error": {"code": "unauthorized", ...}}` from every other route. |

## Fixture-only routes

These are mounted at `/__fixtures/linkedin` only when `SALES0_LINKEDIN_MODE=fixture`. They are listed in `architecture.md` → Fixture LinkedIn corpus. In live mode every `/__fixtures/*` path returns 404.

## DomainError codes

| Code | HTTP (JSON) | Message (user-facing) |
|---|---|---|
| `keyword_invalid` | 400 | "Keyword must be 2–100 characters." |
| `keyword_duplicate` | 409 | "'<text>' is already in your keywords." |
| `offering_invalid` | 400 | "Offering name (1–80) and group (1–60) are required." |
| `offering_duplicate` | 409 | "An offering named '<name>' already exists." |
| `csrf_rejected` | 403 | "Request blocked: it came from another site." Raised by the same-origin middleware for a cross-origin unsafe request (`architecture.md` → Security & Safety). |
| `not_found` | 404 | "That item no longer exists — refresh the page." |
| `job_busy` | 409 | "LinkedIn is busy (<action> in progress) — wait for it to finish." |
| `run_in_progress` | 409 | "A run is already in progress." |
| `not_connected` | 409 | "Connect LinkedIn first (Setup → Connect LinkedIn)." |
| `needs_attention` | 409 | "LinkedIn needs attention: <last_error>. Press Connect LinkedIn in Setup — the sales0 Chrome window opens on LinkedIn so you can resolve it." (Phase 1.1 wording) |
| `account_disabled` | 409 | Phase 5. "LinkedIn account '<label>' is disabled - enable it in Setup." (eligibility, after `run_in_progress`). |
| `safety_cooldown` | 429 | Phase 1.1. "LinkedIn asked us to slow down — next run allowed after HH:MM". `HH:MM` is `safety_cooldown_until` in `SALES0_TIMEZONE`, 24-hour; when that falls on a later local day it reads "HH:MM tomorrow". |
| `no_keywords` | 409 | "Add at least one active keyword in Setup." |
| `daily_run_cap` | 429 | "Daily run limit reached (<n>/<cap>). Runs reset at midnight (<tz>)." |
| `daily_post_cap` | 429 | "Daily post limit reached (<n>/<cap>) — protects your LinkedIn account." |
| `decision_invalid` | 400 | "Choose Accept or Discard for at least one enquiry." Also raised when a target enquiry is still pending triage. |
| `field_invalid` | 400 | Raised by `update_fields` for a priority outside high/medium/low or an inactive/unknown offering, and by `POST /inbox/{id}/fields` when neither field is sent ("Choose a priority or an offering to change."). |
| `triage_failed` | 502 | "AI triage failed: <error>. Try again in a minute." |
| `raw_purged` | 410 | Phase 1.4. "The post text is no longer stored (kept 14 days) — it can't be rescued. Find it again in a later run." |
| `already_rescued` | 409 | Phase 1.4. "This post is already in your inbox." |
| `unauthorized` | 401 | Phase 2. "Please log in." |
| `last_admin` | 409 | "You cannot deactivate/demote the only active admin." |
| `self_lockout` | 409 | "You cannot deactivate your own account - ask another admin." |
| `forbidden` | 403 | "Only an admin can do that." |
| `prospect_closed` | 409 | "This prospect is closed - reopen it first." |
| `stage_invalid` | 400 | "Choose a valid stage." |
| `lead_needs_contact` | 409 | "This prospect has not been contacted yet - mark it Contacted first." |
| `lead_needs_response` | 409 | "No response is recorded yet - press 'Response received' first." |
| `lead_exists` | 409 | "This prospect already has an open lead." |
| `followup_invalid` | 400 | "Choose a valid date for the follow-up." |
| `contact_invalid` | 400 | "A contact needs a name, an email or a LinkedIn URL." |
| `tag_invalid` | 400 | "A tag is 1-40 characters." |
| `merge_self` | 400 | "Choose two different contacts to merge." |
| `competitor_invalid` | 400 | "A competitor needs a name." |
| `sheet_owned` | 409 | "This row comes from the Google Sheet - remove it there (or deactivate it here)." |
| `import_invalid` | 400 | "Choose a CSV file and what it contains." (also: file too large 413 `import_too_large`) |
| `paste_invalid` | 400 | "Paste at least 40 characters of the post." |
| `sync_running` | 409 | "A sync is already running." |
| `llm_auth` | 502 | "Anthropic rejected the key — check SALES0_ANTHROPIC_API_KEY in .env.", or for a key that is not workspace-scoped: "This Anthropic key is not workspace-scoped — set SALES0_ANTHROPIC_WORKSPACE_ID in .env." |

**Phase 5: eligibility is per LinkedIn account** (`run_eligibility(db, now, account_id)`, `start_run(db, actor, linkedin_account_id)`, default = the first enabled account): `account_disabled` follows `run_in_progress`; `needs_attention`, `safety_cooldown`, `not_connected`, `daily_run_cap` and `daily_post_cap` all read that account's status, aborted runs and counters. `GET /api/session` describes the default account.

**`start_run` / eligibility order** (Phase 1.1; the first failing check wins; `Eligibility.reason_code` is the code): `run_in_progress` → `needs_attention` → `safety_cooldown` → `not_connected` → `job_busy` → `no_keywords` → `daily_run_cap` → `daily_post_cap`. Phase 1.4: `daily_post_cap` counts posts **scanned** today (cap 2000) and `daily_run_cap` caps at 4; `POST /runs` returns immediately (the run is `queued`; the work happens on the job thread).

**Routes are unchanged in Phase 1.1.** `/setup/linkedin/connect`, `/connect/cancel`, `/check` and `/status` keep their paths and fragments. Only the card copy changes (`ui.md`). The CLI gains `python -m sales0.cli check-browser` (`architecture.md` → LinkedIn browser).

## Prospect research / summary / notes (q15; `capabilities/prospect-research.md`)
All: acting member required; htmx -> out-of-band card + toast; plain form -> 303 + flash; JSON -> envelope.
- `POST /pipeline/prospects/{id}/research` - run research (website + our data + LinkedIn page text + web search), queue the company-page task; returns the new version.
- `POST /pipeline/prospects/{id}/research/edit` - fields `what_they_do` (required), `size_hints`, `suggested_offering`, `ai_training_needs` / `personalisation_hooks` / `sources` (one per line; sources http(s) only) -> human version.
- `POST /pipeline/prospects/{id}/summary` - refresh the AI account summary (one call). `POST .../summary/edit` - `body` (<= 6000 chars) -> human version.
- `POST /pipeline/prospects/{id}/notes` (`body` <= 4000), `POST /pipeline/notes/{id}/edit`, `POST /pipeline/notes/{id}/delete` - author only (403 `not_owner`).
- `POST /outreach/research` gains `prospect_id` (saves a prospect research version); `POST /outreach/draft` gains `research_doc_id` and reads the prospect's latest usable research + summary.

### Worker API additions (bearer token)
- `POST /api/worker/claim`: request may carry `capabilities: ["company_page"]`; the answer then may carry `task: {task_id, kind: "company_page", slug: "company/<x>"}`. Without capabilities the answer has NO `task` key (old strict workers).
- `POST /api/worker/tasks/{id}/result`: `{outcome: done|safety_stop|session_missing|open_failed|page_error|crashed, kind?, title?, url?, text? (<= 30k), page_loads?, error?}` -> `{status}`; idempotent.

## scraper0 backend
SMA-187 Phase 4; behaviour `capabilities/scraper0-backend.md`, design `architecture.md` → `## scraper0 backend (SMA-187 Phase 4)`.
- `POST /setup/linkedin/accounts/{account_id}/reads` (admin; form `read_backend` = `browser` | `scraper0`, `scraper0_run_as` optional email) -> the accounts card + toast. DomainError `read_backend_invalid` (400), `scraper0_not_configured` (409, scraper0 chosen while `SALES0_SCRAPER0_BASE_URL` / `_API_KEY` are unset), `scraper0_email_missing` (409, scraper0 chosen with no email and an owner without one), `field_invalid` (400, a malformed email).
- `POST /setup/linkedin/accounts/{account_id}/scraper0-check` (admin) -> `setup/_scraper0_status.html` (`#scraper0-status-{id}`, `data-state` = ok | offline | signed_out | not_paired | paused | unreachable | not_configured | no_email). One `GET /v1/runners`; never a read action. `not_configured` is answered for any account; otherwise DomainError `account_disabled` (409, a disabled account) or `account_reads_through_browser` (409, "That account reads LinkedIn with this app's browser - switch Reads through to scraper0 first.") and nothing is sent.
- `POST /scraper0/advance` (editors and admins: a read-only Zer0 viewer session is refused `read_only` 403 like every POST, and the Runs panel omits the poller for it; hosted only, 404 in local mode) -> 204, header `HX-Trigger: scraper0-advanced`. Advances due scraper0 runs / tasks for at most `SALES0_SCRAPER0_STEP_BUDGET_S`.
- `POST /api/scraper0/tick` (outside the login: the `/api/scraper0/` prefix is in `web/auth.py` `OPEN_PATHS`, like `/api/worker/`, and the route checks its own bearer; `Authorization: Bearer $SALES0_SCRAPER0_TICK_TOKEN`, constant-time; 404 when the token is unset or in local mode; 401 `unauthorized` on a wrong token) -> `{"ok": true, "data": {"replies_checked", "steps", "claimed", "runs": [ids], "tasks": [ids], "elapsed_ms"}}`. Then the reply check when it is due (its failure never fails the tick). For an external scheduler (not configured by this phase).
- Changed: `POST /runs/{run_id}/cancel` on a driver-owned run also cancels its in-flight scraper0 job at the next step (the only `POST /v1/jobs/{id}/cancel` sales0 sends). `POST /schedule/profile_watch/run` is no longer refused with `hosted_mode` when the default account reads through scraper0.
- Laptop worker API (`/api/worker/claim`): never hands out a run, watch run or `company_page` task of a scraper0 account. Wire format unchanged.
- `POST /api/worker/claim` with `worker.name` = `scraper0` (any case, surrounding blanks ignored: the hosted driver's `scrape_runs.worker_name`) -> DomainError `worker_name_reserved` (422); no worker row is written and nothing is handed out.
- `POST /api/worker/runs/{run_id}/heartbeat`, `/runs/{run_id}/keywords/{row_id}/posts`, `/runs/{run_id}/keywords/{row_id}/links`, `/runs/{run_id}/complete` on a run the hosted driver owns (`scrape_runs.worker_name = 'scraper0'`) -> DomainError `run_owned_by_scraper0` (409, "Run <id> is driven by the hosted scraper0 driver - a laptop worker cannot report on it."); the run is not touched. The driver calls the services directly, never these routes. An unknown run is still 404, a laptop run unchanged.
- `POST /api/worker/tasks/{task_id}/result` on a scraper0 company-page task (`worker_tasks.read_backend = 'scraper0'`) -> DomainError `task_owned_by_scraper0` (409, "Task <id> is read through scraper0 by the server - a laptop worker cannot report on it."); the task is not touched (status, outcome, result unchanged). The laptop claim never hands such a task out. An unknown task is still 404, a laptop (browser) task unchanged.
- Changed: `POST /setup/linkedin/connect` · `/check` (the connection card, default account) and `POST /setup/linkedin/accounts/{id}/connect` · `/check` refuse an account that reads through scraper0 with DomainError `account_reads_through_scraper0` (409, "That account reads LinkedIn through its scraper0 runner - use Check scraper0, or switch Reads through back to This app's browser first."); no Connect / Re-check job starts.

## Feedback round 2 (q16)
- `POST /pipeline/prospects/{id}/priority` (`priority` = high|medium|low, blank = automatic); `GET /pipeline?priority=&category=&sort=priority`.
- `POST /inbox/{id}/fields` accepts `set_category`; `POST /inbox/{id}/competitor` (admin: `name`, `website`) files the company in Competitors; `GET /inbox?category=`; `POST /inbox/decide` refuses a competitor-categorised accept unless `as_prospect=1` (409 `category_competitor`).
- `POST /pipeline/prospects/{pid}/enquiries/{eid}/category`.
- `POST /pipeline/followups/{id}/channel` (planned channel), `POST /pipeline/followups/{id}/draft` (one AI draft), `POST /pipeline/followups/draft-due` (`next`, optional `prospect_id`; JSON: `drafted / skipped / failed / remaining / stopped / outcomes[]`). Log contact accepts `channel_follow_up_1|2`, `channel_final_follow_up`.
- DomainError codes: `category_invalid`, `category_competitor`, `priority_invalid`, `followup_not_draftable` (409), `follow_up_stopped` (409, send refused).
