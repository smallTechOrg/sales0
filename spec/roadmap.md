# sales0 — Roadmap

## What

sales0 is an AI sales and marketing agent for smallTech. smallTech sells AI corporate workshops, technical AI training (for example "Build your first AI agent" or Claude Code training), AI consulting and build services, and products. Today the team finds buyers by hand-searching LinkedIn posts and tracking them in two Google Sheets: Active Enquiries and Discarded Enquiries. sales0 replaces those sheets. It scrapes requirement posts from LinkedIn on the team's own logged-in session, gently and with safety limits, and merges duplicates. One cheap AI call per enquiry decides genuine or discard, extracts the details and matches a smallTech offering. A human reviews everything in an inbox. Every decision feeds back into the AI. Later phases add a full memory of every company and person (pipeline, timeline, follow-ups), outreach email drafting with human approval, a metrics dashboard that replaces the weekly sheets, and WhatsApp group ingestion.

## Who

| User | Frequency | Primary need |
|---|---|---|
| Marketing person (1–3) | Daily | Triage the inbox of scraped enquiries fast: accept the genuine buyers, discard the rest |
| Sales person | Daily/weekly | Follow up accepted prospects and leads (Phase 2+) |
| Founder | Weekly | Weekly metrics against targets, cost view (Phase 4) |

Phases 1–4 use one shared login. Per-user accounts arrive in Phase 5 (built: `capabilities/per-user-accounts.md`). Every actor-bearing record has a nullable `actor_user_id` from Phase 1 onward, so attribution can be added without reshaping data.

## Success Criteria (product level)

- [ ] A marketing person can add keywords, connect LinkedIn once, press **Run now**, and within one run see AI-triaged enquiry cards (verdict, one-line reason, summary, priority, offering) in the Review inbox. No spreadsheet is involved.
- [ ] The same post found under two keywords, or reposted with identical text, appears as ONE enquiry.
- [ ] The scraper never pushes through a logout, captcha, checkpoint or rate-limit page. It stops the run, marks LinkedIn "Needs attention", and shows an alert banner.
- [ ] Every AI call records tokens and USD cost. Each enquiry card shows its cost, and the totals for today and this month are visible.
- [ ] Every accept, discard and override is stored. Later triage calls use these decisions as examples (the learning loop).
- [ ] Discarded enquiries are kept forever and can be searched. (Phase 1.4: posts the AI skips are kept as a fingerprint, reason and snippet and searched under "Skipped by AI"; their full text is purged after 14 days. Human-discarded enquiries are kept in full.)
- [ ] (Phase 1.4) Each run scans ≥ 200 posts; only AI-relevant posts become enquiries; the same post or author is never stored twice; relevant posts link to the post itself when LinkedIn gives the link.
- [ ] (Phase 2) Every company and person has a full timeline, and follow-ups due today are listed.
- [ ] (Phase 3) No email is ever sent without a human approving that exact message.
- [ ] (Phase 4) The Weekly and Secondary metrics sheets are produced automatically per ISO week.

## Out of Scope (all phases unless noted)

- Sending any message without human approval (never)
- Bypassing LinkedIn security (captcha solving, proxy rotation, account farms): never
- Scraping with any account other than the team's own logged-in session (never)
- Multi-tenant SaaS / billing (never)
- Mobile app (never; the web UI is responsive)
- Scheduled scrape jobs (Phase 4), WhatsApp (Phase 5), import of existing sheets (Phase 2), outreach email (Phase 3)
- LLM models other than the configured Haiku model (never, by user constraint)

## Phases of Development

The phase plan is: **Scaffold → Phase 1 Discovery+Triage+Inbox → Phase 1.1 Real-Chrome connect + robust LinkedIn detection (spec change from the Phase 1 gate) → Phase 1.2 Parse LinkedIn SDUI search results (spec change from the Phase 1.1 gate) → Phase 1.3 marker-free `listitem` results variant (a hot-fix, specified in `architecture.md` → LinkedIn results variants; no roadmap entry) → Phase 1.4 Thorough, idempotent discovery (spec change from the Phase 1.3 gate) → Phase 2 CRM Memory → Phase 3 Research+Outreach → Phase 4 Metrics+Automation → Phase 5 WhatsApp+Accounts+Replies.**

Each phase ends at a human testing gate. All paths below are from `spec/architecture.md` → `## Layout`. Every command runs from the repo root `/Users/sai/Workspace/Code/sales0` (written as `./` below).

---

### Scaffold — Minimal Runnable Skeleton

**Goal:** the layout in `architecture.md` boots on the pinned toolchain, the migration tool is wired, the test harness is green, and the Anthropic key plus the Haiku model slug are proven alive with one real call.

**Single slice: `scaffold`.** It is not parallelised. It owns:

- `pyproject.toml`, `uv.lock`, `.python-version`, `.gitignore`, `.env.example`, `README.md` (initial), `alembic.ini`
- `migrations/env.py`, `migrations/script.py.mako`, `migrations/versions/0001_baseline.py` (creates the `app_meta` table only)
- `src/sales0/__init__.py`, `__main__.py`, `config.py` (ALL Phase-1 settings, see `architecture.md` → Configuration), `logging.py`, `errors.py`, `clock.py`, `cli.py`
- `src/sales0/db/__init__.py`, `db/engine.py`, `db/base.py`, `db/migrate_check.py`, `db/models/__init__.py` (placeholder exporting `AppMeta` only; Phase-1 slice A replaces it)
- `src/sales0/llm/**`: the complete LLM abstraction layer (`client.py`, `anthropic_adapter.py`, `pricing.py`, `errors.py`)
- `src/sales0/web/__init__.py`, `web/app.py`, `web/envelope.py`, `web/middleware.py`, `web/templating.py`, `web/routes/__init__.py`, `web/routes/health.py`
- Placeholder router modules, each exporting `router = APIRouter()` and already registered in `web/app.py`: `web/routes/setup.py`, `web/routes/runs.py`, `web/routes/inbox.py` (all three empty), `web/routes/stubs.py` (at the time held only `GET /`; now `GET /` redirects to `/inbox` and the WhatsApp stub lives here), `src/sales0/linkedin_fixture/__init__.py`, `src/sales0/linkedin_fixture/routes.py`. The fixture router is mounted only when `SALES0_LINKEDIN_MODE=fixture`.
- Placeholder `web/templates/base.html`, `web/templates/error.html` (used by the envelope's full-page error handler) and a placeholder home template ("sales0 is running", since deleted) and `web/static/css/app.css` (one rule) + `web/static/vendor/htmx.min.js` (vendored htmx 2.x)
- `tests/__init__.py`, `tests/conftest.py` (temp SQLite DB + migrations + settings reset), `tests/unit/test_smoke.py`, `tests/integration/test_llm_ping.py`, `tests/integration/test_boot.py`

**Gate (run in order; all must pass):**

```bash
# working directory: /Users/sai/Workspace/Code/sales0
uv sync
uv run playwright install chromium
uv run alembic upgrade head
uv run alembic current                      # must print: 0001_baseline (head)
uv run python -m sales0.cli check-llm       # must print: LLM OK model=claude-haiku-5-5 (exit 0; real call)
uv run python -m sales0                     # launch with the terminal tool's background mechanism
curl -fsS http://127.0.0.1:8765/api/health  # {"ok":true,"data":{"status":"ok","db_revision":"0001_baseline",...}}
uv run pytest tests -q                      # green; includes the real-key ping test
```

Also required: `.env.example` lists every variable in `architecture.md` → Configuration, and `.env` is gitignored. The first commit is pushed and a PR is open (root session).

**How the user tests it:** open http://127.0.0.1:8765/ and see "sales0 is running". Nothing else is expected yet.

---

### Phase 1 — LinkedIn Discovery → AI Triage → Review Inbox

> **Superseded by Phase 1.1 (built; kept for history).** These Phase 1 parts are replaced:
> - Connect opening Playwright's bundled Chromium on a fresh `data/linkedin-profile/`;
> - login detection by the DOM `LOGGED_IN_MARKER` (`#global-nav` …), which never matches current LinkedIn;
> - the class-based post selectors (`update-components-*`, `feed-shared-*`);
> - "missing logged-in marker = logout";
> - `SALES0_LINKEDIN_HEADLESS` (headed live runs);
> - the fixture's `nav.global-nav` markup;
> - step 3 of "How the user tests it" below ("A Chromium window opens").
>
> Everything else in Phase 1 stands.

**Goal:** the full primary journey works on the real LinkedIn session and the real Haiku. The user adds keywords, presses **Connect LinkedIn** (a one-time login in a visible browser window), and presses **Run now**. The run scrapes gently with live progress, merges duplicates, and triages each new enquiry with Haiku. The Review inbox shows the cards. The user accepts (→ Prospect · New), discards (kept and searchable) or overrides, one at a time or in bulk. The run log and the cost per enquiry are visible.

**Capabilities (4):** [search-setup](capabilities/search-setup.md), [linkedin-discovery](capabilities/linkedin-discovery.md), [ai-triage](capabilities/ai-triage.md), [review-inbox](capabilities/review-inbox.md).

**Real vs stubbed surfaces:**

| Surface | Phase 1 state |
|---|---|
| Inbox, Runs, Setup (LinkedIn connection, Keywords, Offerings), header status light, alert banner, cost badge | REAL |
| Nav: Pipeline (Prospects/Leads/Clients), Contacts, Competitors & Groups, Import | Stub page: "Coming in Phase 2" |
| Nav: Outreach | Stub page: "Coming in Phase 3" |
| Nav: Metrics | Stub page: "Coming in Phase 4" |
| Nav: WhatsApp groups | Stub page: "Coming in Phase 5" |

**Independent slices.** A–H fan out concurrently. Each one codes against the contracts in `architecture.md` → `## Contracts` and the schema in `data.md`. "Gate-after" means the slice's own integration tests need the listed slice to have landed. Its code does not wait.

| Slice | Owns (disjoint paths) | Build dependency | Gate-after |
|---|---|---|---|
| **A — Data model + migration** | `src/sales0/db/models/**` (replaces the scaffold placeholder `__init__.py`), `migrations/versions/0002_phase1_discovery.py`, `tests/integration/db/**` | Scaffold | — |
| **B — Triage agent** | `src/sales0/agent/**`, `src/sales0/prompts/**`, `tests/unit/agent/**`, `tests/integration/agent/**`, `tests/support/__init__.py`, `tests/support/fake_llm.py` | Scaffold (uses `sales0.llm`) | A (few-shot loader reads `triage_decisions`) |
| **C — Scraper + fixture LinkedIn** | `src/sales0/scraper/**`, `src/sales0/linkedin_fixture/**` (replaces the placeholder routes), `tests/unit/scraper/**`, `tests/integration/scraper/**` | Scaffold | — (fully independent) |
| **D — Services + discovery job** | `src/sales0/services/**`, `src/sales0/jobs/**`, one startup line in `src/sales0/web/app.py` (`recover_interrupted_runs`; no other app.py edits), `tests/unit/services/**`, `tests/integration/services/**`, `tests/integration/jobs/**` | Contracts of A, B, C | A, B, C |
| **E — UI shell + stubs** | `src/sales0/web/templates/base.html` and `src/sales0/web/templates/error.html` (both replace scaffold placeholders), `src/sales0/web/templates/home.html` (deleted; `/` redirects to `/inbox`), `src/sales0/web/templates/_shell/**`, `src/sales0/web/templates/stubs/**`, `src/sales0/web/static/css/app.css` (replaces placeholder), `src/sales0/web/static/js/app.js`, `src/sales0/web/context.py`, `src/sales0/web/routes/stubs.py`, `tests/integration/web/test_shell.py` | Contract of D (`session_status`, `cost_summary`) | D |
| **F — Setup page** | `src/sales0/web/routes/setup.py`, `src/sales0/web/templates/setup/**`, `tests/integration/web/test_setup_routes.py` | Contracts of D, E (shell blocks/classes) | D, E |
| **G — Runs page** | `src/sales0/web/routes/runs.py`, `src/sales0/web/templates/runs/**`, `tests/integration/web/test_runs_routes.py` | Contracts of D, E | D, E |
| **H — Inbox page** | `src/sales0/web/routes/inbox.py`, `src/sales0/web/templates/inbox/**`, `tests/integration/web/test_inbox_routes.py` | Contracts of D, E | D, E |
| **I — Live E2E + README** | `tests/e2e/**`, `tests/support/live_server.py`, `README.md` (Phase-1 update) | All of A–H | A–H |

**Gate (run in order; all must pass, real Haiku key from `.env`, SQLite production engine):**

```bash
# working directory: /Users/sai/Workspace/Code/sales0
uv sync
uv run alembic upgrade head
uv run alembic current                       # must print: 0002_phase1_discovery (head)
uv run pytest tests/unit -q
uv run pytest tests/integration -q           # real Haiku on the fixture corpus; real SQLite files
uv run pytest tests/e2e -q                   # live server (fixture mode, port 8766) + headless Chromium + real Haiku
uv run python -m sales0                      # launch with the terminal tool's background mechanism (live mode, port 8765)
curl -fsS http://127.0.0.1:8765/api/health   # db_revision "0002_phase1_discovery"
curl -fsS http://127.0.0.1:8765/inbox | grep -q 'Review inbox'
curl -fsS http://127.0.0.1:8765/static/css/app.css | grep -q '.card'
curl -fsS http://127.0.0.1:8765/static/js/app.js | grep -q 'htmx'
curl -fsS http://127.0.0.1:8765/pipeline | grep -q 'Coming in Phase 2'
```

The full suite in one line is `uv run pytest tests -q`.

Gate assertions that the tests must make (see each capability's Success Criteria and `architecture.md` → Fixture LinkedIn corpus):

1. Migration 0002 applies on a fresh SQLite file and seeds exactly the 4 default offerings.
2. Run 1 (fixture corpus, keywords `corporate ai training`, `ai workshop`, `ai consulting`) ends `succeeded` with `posts_seen=9, posts_new=7, posts_dupe=2, enquiries_triaged=7`.
3. The real Haiku verdicts and extraction on the fixture corpus match the expected-outcome table: P1 genuine with email `training@acmelogistics.example`; P2/P3/P9 discard; P6 email null; P8 offering "AI consulting & build services".
4. Run 2 after decisions: `posts_new=2`, and every triage `llm_calls` row of run 2 has `fewshot_count >= 1` (learning loop wired).
5. Keyword `checkpoint-test` → run `aborted` with `abort_reason=checkpoint`, session `needs_attention`, the banner is rendered, and no further keywords are searched.
6. E2E (headless Chromium against the live server) walks setup → connect → run (live progress) → inbox → accept → discard (bulk) → discarded search. It asserts real Haiku content on the cards and a server JSON log line with `"event":"llm_call"` and `"event":"http_request"`. After restarting the server, the accepted enquiry is still under the Accepted tab.

**How the user tests it (handoff seed):**

1. Start the app with `uv run python -m sales0` and open http://127.0.0.1:8765/. You land on the Review inbox, which shows its empty state.
2. Go to **Setup**. Four default offerings are listed and can be edited. Add 3–5 real keywords, for example `corporate AI training`, `GenAI workshop`, `AI training partner`.
3. *(Superseded by Phase 1.1: it is now a real Google Chrome window.)* Click **Connect LinkedIn**. A Chromium window opens. Log in to the team LinkedIn account and finish any 2FA. Within a few seconds of landing on the feed, the header light turns green ("LinkedIn connected") and the window closes.
4. Go to **Runs** and click **Run now**. Live progress shows the current keyword, posts seen, new posts and duplicates. A run takes several minutes on purpose, because of the human-like pacing.
5. When the run finishes, open the **Inbox**. Each card shows the summary, AI verdict with a one-line reason, priority, offering, link to the post, raw text (expand) and cost. Accept a genuine one; it moves to **Accepted** as "Prospect · New". Discard a few in bulk with a reason. Search the **Discarded** tab.
6. Open the run in **Runs** to see the per-keyword log and the cost.
7. Optional offline demo: run `SALES0_LINKEDIN_MODE=fixture uv run python -m sales0` and add the keyword `ai workshop` to try the flow without LinkedIn.
8. Stubs: Pipeline, Contacts, Competitors & Groups, Import, Outreach, Metrics and WhatsApp show "Coming in Phase N". This is expected, not a bug.

---

### Phase 1.1 — Real-Chrome connect + robust LinkedIn detection

**Why (user gate evidence, binding).** At the Phase 1 gate, two things went wrong:
- **(a)** Connect opened Playwright's bundled Chromium on a fresh profile, which looked like a separate incognito window.
- **(b)** The user logged in, including 2FA, and reached LinkedIn. sales0 stayed on "Waiting… Finish any 2FA", because its logged-in marker (`#global-nav` / `header.global-nav` / `nav.global-nav__nav`) does not exist on current LinkedIn, which ships obfuscated class names.

The user chose: real Google Chrome, log in once.

**Goal:**
- **Connect LinkedIn** opens the user's installed **Google Chrome** on a dedicated sales0 profile. The user logs in and finishes 2FA once, the light turns green within seconds, and the window closes.
- **Run now** then works invisibly (headless, same profile).
- Login and safety detection rely on the session cookie, the final URL and the HTTP status, never on DOM classes.
- Post parsing survives LinkedIn's obfuscated markup through stable attributes and URL patterns.
- Layout drift is always visible.
- A safety cool-down and keyword stamping protect the account after a stop.
- The test harness can never touch the user's server on port 8765.

**Capabilities touched (3):** [linkedin-discovery](capabilities/linkedin-discovery.md) (connect, detection, parsing, drift, safety, cool-down), [search-setup](capabilities/search-setup.md) (keyword stamping, Safety limits rows), [review-inbox](capabilities/review-inbox.md) (unchanged behaviour; it is re-proven end-to-end through the new parsing paths). HOW: `architecture.md` → `## LinkedIn browser (Phase 1.1)`, Discovery run data flow steps 2/3/6/6c/7, Conventions (Migrations, Tests), Configuration. Schema: no change (`data.md` → Phase 1.1). Out of scope: browser extensions, reading the user's own Chrome cookie store or profiles, pairing tokens, and captcha solving (never).

**Real vs stubbed:**
- Setup's LinkedIn card (browser line, new copy), the Runs drift alert and cool-down reason, and the `check-browser` CLI are REAL.
- Every Phase-1 stub stays a labelled stub.

**Independent slices.** R1–R7 fan out concurrently, coding against `architecture.md` → Contracts and `## LinkedIn browser`. Paths are disjoint. "Gate-after" means the slice's own integration tests need the listed slice to have landed; its code does not wait.

| Slice | Owns (disjoint paths) | Build dependency | Gate-after |
|---|---|---|---|
| **R1 — Browser + login** | `src/sales0/scraper/browser.py`, `scraper/connect.py`, `scraper/session_check.py`, `src/sales0/cli.py` (`check-browser`), `src/sales0/config.py`, `.env.example`, `pyproject.toml` (ONLY the new `chrome` marker line), `tests/unit/scraper/test_browser_options.py`, `tests/unit/scraper/test_resolve_browser.py`, `tests/unit/test_cli_check_browser.py`, `tests/unit/test_config.py` (Phase 1.1 settings), `tests/integration/scraper/test_connect_and_session.py`, `tests/integration/scraper/test_real_chrome.py`, `tests/integration/test_check_browser_cli.py` | R2 contracts (`detection`, `types`, `errors`) | R2, R3 |
| **R2 — Detection, parsing, saved pages** | `src/sales0/scraper/selectors.py`, `scraper/detection.py`, `scraper/parsing.py`, `scraper/relative_time.py`, `scraper/search.py`, `scraper/types.py`, `scraper/errors.py`, `tests/unit/scraper/test_classify_page.py`, `tests/unit/scraper/test_parsing.py`, `tests/unit/scraper/test_relative_time.py`, `tests/integration/scraper/test_search.py`, `tests/integration/scraper/test_dom_contract.py`, `tests/integration/scraper/test_saved_pages.py`, `tests/fixtures/linkedin_pages/**` | R1 contract (`open_context`, `verify_in_context`) | R1, R3 |
| **R3 — Fixture LinkedIn modernised** | `src/sales0/linkedin_fixture/**` (current-markup templates, the 2FA login flow, `logout-test`, text-only no-results), `tests/integration/scraper/conftest.py` (`fixture_linkedin_server`), `tests/integration/scraper/test_fixture_routes.py`, `tests/unit/scraper/test_fixture_corpus.py`, `tests/unit/scraper/test_fixture_markup.py` (no legacy classes / `global-nav`). Care: R1's and R2's integration tests run against this fixture, so the markup contract in `architecture.md` → Fixture markup is binding. | none | — |
| **R4 — Services + jobs** | `src/sales0/services/**` (`safety_cooldown_until`, eligibility order, `keyword_outcome`, `layout_warnings`, `SessionStatusView` browser/cool-down fields, needs-attention wording), `src/sales0/jobs/**` (stamp the tripping keyword, `SessionMissing` → failed + `not_connected`, connect/check job messages incl. `BrowserUnavailable`, `scrape_*` log fields), `tests/unit/services/**`, `tests/integration/services/**` (incl. `test_safety_cooldown.py`), `tests/integration/jobs/**` | R1/R2 contracts | R1, R2, R3 |
| **R5 — Web** | `src/sales0/web/routes/setup.py` (Safety-limits rows), `web/routes/runs.py`, `web/context.py`, `web/templates/setup/**`, `web/templates/runs/**`, `web/static/css/app.css` (`.banner--warn` only), `tests/integration/web/**` (incl. new `test_every_page_renders.py`, `test_runs_cooldown.py`, drift-alert and browser-note tests) | R4 contracts (views) | R4 |
| **R6 — Test harness** | `tests/conftest.py` (dead-port pin, 8765 guard + `guard_violations` + per-test check, cool-downs 0, channel `chromium`, `reset_browser_cache` seam, no `SALES0_LINKEDIN_HEADLESS`), `tests/unit/test_test_isolation.py` | R1 contract (setting names) | R1 |
| **R7 — E2E + README** | `tests/e2e/**` (journey through the 2FA fixture connect; safety e2e incl. `logout-test`; drift-alert and cool-down e2e), `tests/support/live_server.py` (Phase 1.1 env, refuses port 8765), `README.md` (Chrome connect, one-time re-login after upgrade, old profile dirs, `check-browser`, `SALES0_LINKEDIN_BROWSER_CHANNEL`) | all | R1–R6 |

**Gate (run in order; all must pass; real Haiku key from `.env`; SQLite production engine; never port 8765, never `data/sales0.db`, never the repo's `data/` profiles):**

```bash
# working directory: /Users/sai/Workspace/Code/sales0
GATE_TMP="$(mktemp -d)"
uv sync
uv run playwright install chromium
SALES0_DATABASE_URL="sqlite:///$GATE_TMP/gate.db" uv run alembic upgrade head
SALES0_DATABASE_URL="sqlite:///$GATE_TMP/gate.db" uv run alembic current     # must print: 0002_phase1_discovery (head)
uv run pytest tests/unit -q
uv run pytest tests/integration -q          # real Haiku; fixture LinkedIn; real headless Chrome (marker chrome) on this Mac
uv run pytest tests/e2e -q                  # live server on 8766 (fixture mode) + headless Chromium + real Haiku
# boot gate (live mode, temp DB + data dir) — launch with the terminal tool's background mechanism:
SALES0_PORT=8767 SALES0_LINKEDIN_MODE=live SALES0_DATABASE_URL="sqlite:///$GATE_TMP/gate.db" SALES0_DATA_DIR="$GATE_TMP/data" uv run python -m sales0
curl -fsS http://127.0.0.1:8767/api/health                                   # "db_revision":"0002_phase1_discovery"
curl -fsS http://127.0.0.1:8767/setup | grep -q 'Connect LinkedIn'
curl -fsS http://127.0.0.1:8767/setup | grep -q 'Browser: Google Chrome'
curl -fsS http://127.0.0.1:8767/setup | grep -q 'Cool-down after rate limit'
curl -fsS http://127.0.0.1:8767/runs | grep -q 'Run now'
curl -fsS http://127.0.0.1:8767/inbox | grep -q 'Review inbox'
curl -fsS http://127.0.0.1:8767/pipeline | grep -q 'Coming in Phase 2'
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8767/__fixtures/linkedin/feed/   # must print: 404
# stop the 8767 server, then the real local browser smoke (about:blank only, throwaway profile):
uv run python -m sales0.cli check-browser   # must print exactly one line: browser OK channel=chrome version=156.<…>  (exit 0)
```

Gate assertions the tests must make (beyond the Phase 1 set, which must stay green):
1. `classify_page` gives the manifest verdict for every saved sample, both pure and in a real headless browser. The saved results sample parses to the 6 pinned posts, and the drifted sample gives `drift_warning=True`.
2. The fixture pages carry no legacy classes and no `global-nav`. The run 1 / run 2 corpus counts (9/7/2, then 11/2/9) hold through the data-id, `/feed/update/` and `/posts/` fallback shapes.
3. Fixture Connect through login → 2FA → remember-browser → feed succeeds, and not before the feed. Re-check is headless.
4. `logout-test`, `checkpoint-test`, `checkpoint-scroll-test`, `captcha-test`, `ratelimit-test` and `ratelimit-scroll-test` → `aborted` with the matching reason, `needs_attention`, banner. The tripping keyword is stamped. A no-cookie profile → `failed` + `not_connected`, with no cool-down.
5. Cool-down 60/15 with injected `now`, in the order `needs_attention` → `safety_cooldown`. Re-check doesn't clear it.
6. `layout-drift-test` → keyword `warning`, `layout_warnings=1`, `#run-drift-alert` rendered.
7. Every page route renders 200 with its key text in every seeded state (`test_every_page_renders.py`).
8. The port guard is active: 8765 is refused and recorded. Tests never use the dev DB.
9. Real Chrome headless: `navigator.webdriver` false, no `HeadlessChrome`, `Chrome/156.`.

**How the user tests it (handoff seed):**

1. Stop the running sales0 (Ctrl-C in its terminal), then restart it with `uv run python -m sales0` and open http://127.0.0.1:8765/setup.
2. The LinkedIn card shows "Browser: Google Chrome 156". **Note:** your Phase-1 login was stored in the built-in browser's profile (`data/linkedin-profile/`). Chrome does not reuse it, so you log in once more. The card may still say "Connected" from Phase 1. If you press Run now before reconnecting, the run stops at once with "Not logged in to LinkedIn in sales0's browser — press Connect LinkedIn in Setup". No LinkedIn page is opened, and there is no penalty.
3. Click **Connect LinkedIn**. A real **Google Chrome** window opens: Chrome's own icon and a normal window, on LinkedIn's login page, separate from your everyday Chrome profile. The card says "Log in and finish LinkedIn's 2FA in the Chrome window — this is one time only." Chrome may show a bar saying it is controlled by automated test software. That is sales0's window and is expected.
4. Log in, finish the 2FA and any "remember this browser" prompt. Within a few seconds of your feed appearing, the header light turns green ("LinkedIn connected") and the window closes by itself.
5. Click **Re-check**. It turns green again with **no window**.
6. Go to **Runs** and click **Run now**. **No browser window appears.** Live progress shows the keyword, posts seen, new posts and duplicates. A run still takes several minutes on purpose.
7. When it finishes, open the **Inbox**: AI-triaged cards as in Phase 1.
8. If a run shows a yellow "LinkedIn's page layout may have changed" alert or a "Layout warning" badge, open the run. The per-keyword Message says what couldn't be read. Please report that keyword. It is a warning, not a bug in your account.
9. If LinkedIn ever shows a checkpoint or rate limit, the run stops with the red banner. After you resolve it (Connect LinkedIn opens the window on LinkedIn), Run now stays disabled until the time shown ("LinkedIn asked us to slow down — next run allowed after HH:MM").
10. Optional: `uv run python -m sales0.cli check-browser` prints `browser OK channel=chrome version=156.…` without opening LinkedIn.
11. Housekeeping: `data/linkedin-profile-fixture/` is unused and may be deleted. Keep `data/linkedin-profile/` only if you might ever run without Google Chrome.
12. Stubs unchanged: Pipeline, Contacts, Competitors & Groups, Import, Outreach, Metrics and WhatsApp show "Coming in Phase N".

---

### Phase 1.2 — Parse LinkedIn SDUI search results

**Why (user gate evidence, binding).** One real headless capture of a content search on the sales0 profile showed LinkedIn's new SDUI results markup: no `urn:li:activity`, no `data-urn`/`data-id`, no `/feed/update/` or `/posts/` links, obfuscated classes. The Phase 1.1 parser found 0 cards and the run showed the drift warning. The stable anchors are `data-view-name` (`feed-full-update`, `feed-actor`, `feed-commentary`, `feed-control-menu`), `data-testid` (`expandable-text-box`, `expandable-text-button`, `lazy-column`), `role="listitem"` and `componentkey`.

**Goal:** Run now on real LinkedIn produces enquiries again. Posts are parsed from the SDUI structure (the URN layout stays as the fallback), identified and de-duplicated without URNs, dated from the relative time, and linked to the post when "Copy link to post" yields it, else to the author profile, labelled honestly. Drift stays visible. No schema change.

**Capabilities touched (3):** [linkedin-discovery](capabilities/linkedin-discovery.md) (SDUI parsing, identity, permalink capture, drift), [review-inbox](capabilities/review-inbox.md) (card link label; behaviour otherwise unchanged), [search-setup](capabilities/search-setup.md) (no UI change; the new `SALES0_SCRAPE_PERMALINK_MAX_PER_KEYWORD` limit). HOW: `architecture.md` → `## LinkedIn SDUI search results (Phase 1.2)`, Fixture markup (Phase 1.2), Contracts, Configuration, Logging. Schema: none (`data.md` → Phase 1.2). Out of scope: visiting post pages to find permalinks, reading the system clipboard, comments/reactions, scraping the "People" or "Jobs" tabs.

**Real vs stubbed:** everything touched is REAL; every Phase-1 stub stays a labelled stub.

**Independent slices.** S1–S6 fan out concurrently against the contracts in `architecture.md`. Paths are disjoint. "Gate-after" = the slice's own tests need that slice landed; its code does not wait.

| Slice | Owns (disjoint paths) | Build dependency | Gate-after |
|---|---|---|---|
| **S1 — Sanitised SDUI sample** | `tests/fixtures/linkedin_pages/search_results_sdui.html` (new), `tests/fixtures/linkedin_pages/manifest.json` (adds the `search_results_sdui` case + its `synthetic` block; existing cases untouched), `tests/unit/scraper/test_sdui_sample_sanitized.py` (new). Reads the raw capture from the scratchpad path in `architecture.md`; never copies it into the repo. | none | S2 (`test_saved_pages.py` parses it) |
| **S2 — SDUI parse** | `src/sales0/scraper/selectors.py`, `scraper/parsing.py`, `scraper/detection.py`, `scraper/relative_time.py`, `scraper/types.py`, `scraper/urls.py` (`link_kind_of`, `profile_slug`, `canonical_post_url`), `tests/unit/scraper/test_parsing.py`, `tests/unit/scraper/test_parsing_sdui.py` (new; pure `parse_cards` over raw dicts incl. text-less containers), `tests/unit/scraper/test_relative_time.py`, `tests/unit/scraper/test_urls.py` (new), `tests/unit/scraper/test_errors_and_types.py`, `tests/unit/scraper/test_classify_page.py`, `tests/integration/scraper/test_saved_pages.py` (new manifest keys `strategy`, `refs`, `link_kinds`), `tests/integration/scraper/test_dom_contract.py` | none (contract in `architecture.md`) | S1, S4 |
| **S3 — Permalink + search** | `src/sales0/scraper/permalink.py` (new), `scraper/search.py`, `scraper/pacing.py` (`Pacer.short`), `src/sales0/config.py` + `.env.example` (`SALES0_SCRAPE_PERMALINK_MAX_PER_KEYWORD`), `tests/unit/test_config.py`, `tests/unit/scraper/test_permalink.py` (new; hook/take JS strings and the eligibility + cap + 3-miss logic with a fake page), `tests/unit/scraper/test_pacing.py`, `tests/integration/scraper/test_search.py`, `tests/integration/scraper/test_permalink_capture.py` (new: clipboard isolation, cap 0/1/default, 3-miss stop, only "Copy link to post" clicked, checkpoint after each action), `tests/integration/scraper/test_real_chrome.py` (`ai workshop` still 4 posts, now through SDUI + copy link in real Chrome) | S2 contract (raw dict keys, `post_from_raw`/`parse_cards` signatures, selector names) | S2, S4 |
| **S4 — Fixture SDUI markup** | `src/sales0/linkedin_fixture/**` (SDUI templates, control-menu variants, `posts.json` `component_key` + `copy_link`, `FixturePost.key_for` / `possible_refs`, `legacy-urn-test`, `permalink-miss-test`, SDUI drift page, lazy pages), `tests/integration/scraper/conftest.py` (only if the server fixture needs it), `tests/integration/scraper/test_fixture_routes.py`, `tests/unit/scraper/test_fixture_corpus.py`, `tests/unit/scraper/test_fixture_markup.py` (no `urn:li:`, `/feed/update/`, `/posts/` in SDUI pages; no legacy classes / `global-nav`) | none | — |
| **S5 — Services, jobs, card link** | `src/sales0/services/dedupe.py` (match order, `near_duplicate`, alias, link upgrade), `services/views.py` (`link_kind`), `services/inbox.py`, `services/runs.py` (`text` field label + denominator), `src/sales0/jobs/discovery_job.py` (`scrape_keyword` fields `strategy`, `permalink_attempts`, `permalinks_found`), `src/sales0/web/templates/inbox/_card.html` (link label + `a.enquiry__link[data-link-kind]`), `tests/unit/services/**`, `tests/integration/services/**` (incl. `helpers.py`), `tests/integration/jobs/**`, `tests/integration/web/test_inbox_routes.py` | S2 contract (`ScrapedPost`, `link_kind_of`, `profile_slug`) | S2, S3, S4 |
| **S6 — E2E + README** | `tests/e2e/**` (`_flows.card` locates by `FixturePost.possible_refs()`; asserts "View post ↗" on P5 and "Author profile (post link unavailable) ↗" on P1; run counts), `tests/support/live_server.py` (only if env needs it), `README.md` (SDUI note, the new limit, what the two link labels mean, the clipboard is never touched) | all | S1–S5 |

**Gate (run in order; all must pass; real Haiku key from `.env`; SQLite production engine; never port 8765, never `data/sales0.db`, never the repo's `data/` profiles; no automated test opens real LinkedIn):**

```bash
# working directory: /Users/sai/Workspace/Code/sales0
GATE_TMP="$(mktemp -d)"
uv sync
uv run playwright install chromium
SALES0_DATABASE_URL="sqlite:///$GATE_TMP/gate.db" uv run alembic upgrade head
SALES0_DATABASE_URL="sqlite:///$GATE_TMP/gate.db" uv run alembic current     # must print: 0002_phase1_discovery (head)
test -z "$(git ls-files | grep -i 'scratchpad\|capture/')"                    # the raw capture is never in the repo
uv run pytest tests/unit -q                 # incl. test_sdui_sample_sanitized.py, test_parsing_sdui.py, test_permalink.py
uv run pytest tests/integration -q          # real Haiku; fixture LinkedIn (SDUI); saved SDUI sample in headless Chromium; real headless Chrome (marker chrome)
uv run pytest tests/e2e -q                  # live server on 8766 (fixture mode) + headless Chromium + real Haiku
# boot gate (live mode, temp DB + data dir) — launch with the terminal tool's background mechanism:
SALES0_PORT=8767 SALES0_LINKEDIN_MODE=live SALES0_DATABASE_URL="sqlite:///$GATE_TMP/gate.db" SALES0_DATA_DIR="$GATE_TMP/data" uv run python -m sales0
curl -fsS http://127.0.0.1:8767/api/health                                   # "db_revision":"0002_phase1_discovery"
curl -fsS http://127.0.0.1:8767/setup | grep -q 'Connect LinkedIn'
curl -fsS http://127.0.0.1:8767/runs | grep -q 'Run now'
curl -fsS http://127.0.0.1:8767/inbox | grep -q 'Review inbox'
curl -fsS http://127.0.0.1:8767/pipeline | grep -q 'Coming in Phase 2'
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8767/__fixtures/linkedin/feed/   # must print: 404
# stop the 8767 server, then the real local browser smoke (about:blank only, throwaway profile):
uv run python -m sales0.cli check-browser   # must print exactly one line: browser OK channel=chrome version=156.<…>  (exit 0)
```

Gate assertions the tests must make (beyond the Phase 1 + 1.1 sets, which stay green): the Phase 1.2 success criteria in [linkedin-discovery](capabilities/linkedin-discovery.md), in particular:
1. Saved SDUI sample → 6 pinned posts, `strategy=sdui`; sanitisation test green; legacy sample + `legacy-urn-test` → `strategy=urn`.
2. Fixture run counts 9/7/2/7 then 11/2/9/2 with no URN in the DOM; P1 and P7 merge by content.
3. Permalink capture: P5 "View post ↗" with a clean `/feed/update/<urn>/` link; P1 "Author profile (post link unavailable) ↗"; only "Copy link to post" is ever clicked; cap 0/1 and the 3-miss stop hold; the page's original clipboard is never called.
4. `layout-drift-test` (SDUI listitems, 0 posts) → `warning`, `layout_warnings=1`; text misses → `warning` "couldn't read post text".
5. `scrape_keyword` log lines carry `strategy`, `permalink_attempts`, `permalinks_found`.

**How the user tests it (handoff seed):**

1. Stop sales0, restart it with `uv run python -m sales0`, open http://127.0.0.1:8765/runs. No re-login is needed (the sales0 Chrome profile is unchanged).
2. Click **Run now** with 1–2 real keywords. No window appears. The run takes longer than before, on purpose: for posts without a link, sales0 opens the post's "…" menu and presses "Copy link to post", slowly. Your computer's clipboard is not changed.
3. When it finishes, the run shows posts seen > 0 and **no** yellow layout alert. If the alert does show, open the run and report the keyword's Message.
4. In the **Inbox**, each card links either **"View post ↗"** (opens the post) or **"Author profile (post link unavailable) ↗"** (opens the author's profile — the post is in their recent activity). Both are expected.
5. Run again later with the same keywords: the same posts do not appear twice (they count as duplicates); a card that showed "Author profile" may now show "View post".
6. Optional: set `SALES0_SCRAPE_PERMALINK_MAX_PER_KEYWORD=0` in `.env` and restart to skip the menu clicks entirely (faster runs; every new card links to the author profile).
7. Stubs unchanged: Pipeline, Contacts, Competitors & Groups, Import, Outreach, Metrics and WhatsApp show "Coming in Phase N".

---

### Phase 1.4 — Thorough, idempotent discovery

**Why (user gate evidence, binding).** One keyword, "agentic ai training", ran with caps of 15 posts / 4 scrolls / 1 keyword: 9 posts seen, 5 new, and Haiku correctly discarded all 5 (event promotions and thought leadership) because the keyword was a TOPIC, not buyer intent. The user wants discovery "way more thorough": each run should scan ≥ 200 candidate posts; a post stored only if relevant; no post and no LinkedIn profile ever stored twice; a link to the relevant post (the listitem-variant cards had none); and prospects tracked later from their LinkedIn profile.

**Goal:** press **Run now** once and get a long background run (1–3 h, progress live, resumable after a restart) that searches a library of ~60 buyer-intent phrases deeply (sorted latest, past week then past month, up to 80 posts per keyword), scans ≥ 200 posts, triages only posts it has never seen (4 at a time), and files only the relevant ones in the Review inbox, each with a "View post" link. Everything the AI skips is kept as a searchable one-line record under **Skipped by AI** with one-click Rescue. Authors are remembered once each. The run summary states scanned vs relevant honestly.

**Capabilities touched (4):** [linkedin-discovery](capabilities/linkedin-discovery.md) (depth, caps, resumable runs, after-triage permalinks on every card tier, profiles), [ai-triage](capabilities/ai-triage.md) (triage-before-storage, concurrency, prompt v2, eval set), [review-inbox](capabilities/review-inbox.md) (relevant-only inbox, Skipped by AI, Rescue/Override, View post), [search-setup](capabilities/search-setup.md) (60-phrase library, yield stats). HOW: `architecture.md` → `## Thorough discovery (Phase 1.4)`, Configuration, Contracts. Schema: `data.md` → Phase 1.4 (migration `0003_phase1_4_seen_posts`; later phases renumber to 0004–0007). AI: `agent.md` → Concurrency, Prompt v2. UI: `ui.md`. Out of scope: scheduled runs (Phase 4), visiting post pages, the People/Jobs tabs, LLM models other than Haiku, automatic keyword deactivation, creating prospects from profiles (Phase 2 — Phase 1.4 only provides the identity and the `tracked` flag).

**Real vs stubbed:** everything touched is REAL. Every Phase-1 nav stub stays a labelled stub.

**Independent slices.** A–F build concurrently against `architecture.md` → `## Thorough discovery (Phase 1.4)`; the signatures there are the only coupling. Paths are disjoint. "Gate-after" = the slice's own integration tests need that slice landed; its code does not wait. Slice A writes `services/keyword_library.py` (pure data) and the config names FIRST because B, C and the fixture import them. Tests that encode superseded behaviour (see each capability's "Superseded" criteria) are updated by the slice that owns the path.

| Slice | Owns (disjoint paths) | Build dependency | Gate-after |
|---|---|---|---|
| **A — Schema, config, keyword data** | `src/sales0/db/models/seen_posts.py`, `db/models/profiles.py` (new); edits to `db/models/keywords.py`, `runs.py`, `enquiries.py`, `llm_calls.py`, `enums.py`, `__init__.py`; `migrations/versions/0003_phase1_4_seen_posts.py`; `src/sales0/config.py`, `.env.example`; `src/sales0/services/keyword_library.py`; `tests/conftest.py`, `tests/unit/test_config.py`, `tests/unit/test_test_isolation.py`, `tests/unit/services/test_keyword_library.py`, `tests/integration/db/**` (incl. `test_migration_0003.py`, model tests) | Phase 1.3 | — |
| **B — Services** | `src/sales0/services/profiles.py`, `seen_posts.py` (new); edits to `services/keywords.py`, `runs.py`, `views.py`, `inbox.py`; `tests/unit/services/**` (except `test_keyword_library.py`), `tests/integration/services/**` | A contract (`data.md`), existing `TriageOutcome`/`ScrapedPost` | A |
| **C — Scraper depth + fixture** | `src/sales0/scraper/**` (`search.py` `scan`/`capture_links`, `permalink.py` listitem tier, `urls.py` sort, `selectors.py`, `parsing.py`, `types.py`), `src/sales0/linkedin_fixture/**` (`bulk.py`, infinite scroll route, listitem + SDUI variants for bulk), `tests/unit/scraper/**`, `tests/integration/scraper/**`, `tests/fixtures/linkedin_pages/**` | A (setting names, `keyword_library`) | A |
| **D — Triage** | `src/sales0/agent/**` (`batch.py`, `schemas.py` `subject`, `nodes.py` `triage-v2`), `src/sales0/prompts/**`, `tests/support/fake_llm.py` (`with_oracle`), `tests/support/__init__.py`, `tests/unit/agent/**`, `tests/integration/agent/**` (incl. `eval_set.py`, `test_triage_eval.py`) | Phase 1 | — |
| **E — Discovery job** | `src/sales0/jobs/**` (`discovery_job.py` keyword loop; summary; resume), `src/sales0/web/app.py` (the two startup lines only), `tests/unit/jobs/**`, `tests/integration/jobs/**` | Contracts of A, B, C, D | A, B, C, D |
| **F — Web UI** | `src/sales0/web/routes/setup.py`, `routes/runs.py`, `routes/inbox.py`, `web/templates/setup/**`, `web/templates/runs/**`, `web/templates/inbox/**`, `web/templates/_shell/**`, `web/static/css/app.css`, `web/static/js/app.js`, `web/context.py`, `web/templating.py`, `tests/integration/web/**` (incl. `test_every_page_renders.py` with the new routes and states) | B views | B |
| **G — E2E, cross-slice tests, README** | `tests/e2e/**`, `tests/support/live_server.py` (seeding off, `SALES0_SCRAPE_MAX_KEYWORDS_PER_RUN=6`, ports 8766+), `tests/integration/pipeline/**` (≥ 200-scan run, two-run idempotency, resume, permalink ordering, purge-on-run-start; uses the fake-LLM oracle + `bulk.expected_verdict`), `README.md` | All | A–F |

**Gate (run in order; all must pass; real Haiku key from `.env`; SQLite production engine; never port 8765, never `data/sales0.db`, never the repo's `data/` profiles; no automated test opens real LinkedIn):**

```bash
# working directory: /Users/sai/Workspace/Code/sales0
GATE_TMP="$(mktemp -d)"
uv sync
uv run playwright install chromium
SALES0_DATABASE_URL="sqlite:///$GATE_TMP/gate.db" uv run alembic upgrade head
SALES0_DATABASE_URL="sqlite:///$GATE_TMP/gate.db" uv run alembic current     # must print: 0003_phase1_4_seen_posts (head)
test -z "$(git ls-files | grep -i 'scratchpad\|capture/')"                    # the raw capture is never in the repo
# unit, integration and e2e run CONCURRENTLY: each uses its own temp DBs/profiles; ports are ephemeral (integration) or 8766 (e2e)
uv run pytest tests/unit -q &            P1=$!
uv run pytest tests/integration -q &     P2=$!   # real Haiku (incl. the >=40-post eval); fixture LinkedIn; real headless Chrome (marker chrome); ~10-15 min
uv run pytest tests/e2e -q &             P3=$!   # live server on 8766 (fixture mode) + headless Chromium + real Haiku
RC=0; for P in $P1 $P2 $P3; do wait $P || RC=1; done; test $RC -eq 0
# boot gate (live mode, temp DB + data dir; startup seeds the 60 suggested keywords) — launch with the terminal tool's background mechanism:
SALES0_PORT=8767 SALES0_LINKEDIN_MODE=live SALES0_DATABASE_URL="sqlite:///$GATE_TMP/gate.db" SALES0_DATA_DIR="$GATE_TMP/data" uv run python -m sales0
curl -fsS http://127.0.0.1:8767/api/health                                   # "db_revision":"0003_phase1_4_seen_posts"
curl -fsS http://127.0.0.1:8767/setup | grep -q 'Add suggested keywords'
test "$(curl -fsS http://127.0.0.1:8767/setup | grep -o 'data-keyword-id' | wc -l)" -eq 60
curl -fsS http://127.0.0.1:8767/inbox | grep -q 'Review inbox'
curl -fsS 'http://127.0.0.1:8767/inbox?tab=skipped' | grep -q 'Skipped by AI'
curl -fsS http://127.0.0.1:8767/runs | grep -q 'Run now'
curl -fsS http://127.0.0.1:8767/pipeline | grep -q 'Coming in Phase 2'
curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8767/__fixtures/linkedin/feed/   # must print: 404
# stop the 8767 server, then the real local browser smoke (about:blank only, throwaway profile):
uv run python -m sales0.cli check-browser   # must print exactly one line: browser OK channel=chrome version=156.<…>  (exit 0)
```

Gate assertions the tests must make (beyond the Phase 1–1.3 sets, which stay green except where a capability marks a criterion "Superseded"): the Phase 1.4 success criteria in [linkedin-discovery](capabilities/linkedin-discovery.md), [ai-triage](capabilities/ai-triage.md), [review-inbox](capabilities/review-inbox.md) and [search-setup](capabilities/search-setup.md), in particular:
1. Migration 0003 on a populated 0002 DB: counts and FKs survive; exactly the never-touched AI-discards move to `seen_posts`; the frozen fingerprint equals the app's.
2. Seeding: 60 keywords, idempotent, never overwrites an edit.
3. A fixture run over ≥ 6 bulk keywords scans ≥ 200 posts (each keyword ≤ 80, two date-filter passes, infinite scroll), with `scan` → `register` → `triage` → `capture_links` in that order per keyword.
4. Two consecutive runs on the same fixture: run 2 has 0 new, 0 relevant, unchanged `enquiries` and `seen_posts` counts, 0 new triage calls; the author profile rows are unchanged except `posts_seen`/`last_seen_at`.
5. Real Haiku eval: ≥ 90 % accuracy on ≥ 40 labelled posts, 0 hallucinated emails/phones; max concurrent triage calls == 4.
6. Run 1 / run 2 corpus counts 9/7/2/relevant 4/skipped 3, then 11/2/9/relevant 1/skipped 1.
7. Permalinks only for genuine posts, on both the SDUI and `listitem` fixture variants; cap and 3-miss stop hold; only "Copy link to post" is clicked.
8. Purge at run start; Rescue works before the purge and returns `raw_purged` after; a purged post re-found makes no row and no LLM call.
9. A restart mid-run → `aborted` (restart message, no cool-down); the next run plans the un-run keywords first.
10. E2E: Setup → **Add suggested keywords** (60) → **Run now** returns in < 2 s and the live counters move → run `succeeded` with scanned ≥ 200 → the inbox shows only genuine cards (real Haiku content, "View post ↗" on at least one) → Skipped by AI is non-empty and searchable → Rescue one → second **Run now** shows New 0 / Relevant 0.

**How the user tests it (handoff seed):**

1. Stop sales0, run `uv run alembic upgrade head` once (the app refuses to start on an old database and tells you so), then start it with `uv run python -m sales0` and open http://127.0.0.1:8765/setup. No re-login is needed. Your existing keywords are untouched. Unreviewed posts the AI had already discarded move quietly to Skipped by AI; everything you decided stays where it was.
2. **Setup → Keywords** now lists 60 buyer-intent phrases under the four offerings ("looking for AI trainer", "corporate AI training", "Claude Code trainer", "hiring AI consultant" …). Edit, switch off or remove any; press **Add suggested keywords** to see "Added 0 · 60 already present". Your own topic keywords stay allowed.
3. Go to **Runs** and press **Run now**. It returns at once. The panel shows live counters (Scanned · New to us · Already seen · Relevant · Skipped by AI · Post links) and "Keyword 7/40". A run takes **1–3 hours on purpose** (human pacing, deep scrolling); you can close the tab, and the server keeps working. If you restart the server mid-run, it reads "Interrupted…" and the next Run now continues with the keywords it hadn't reached.
4. When it finishes, the summary says honestly how many posts were scanned (expect 200+), how many were new, and how many were relevant (a few percent is normal). Open the **Inbox**: only relevant posts are there, each with **View post ↗** (or "Author profile (post link unavailable)" plus when it was posted). 
5. Open **Inbox → Skipped by AI**: the posts the AI rejected, with the reason. Search "freelance" or an author. Press **Rescue → enquiry** on one the AI got wrong (it moves to To review), or **Override: accept**. Your corrections teach the AI.
6. Run again later: the same posts count as "Already seen", nothing is triaged twice, nothing is duplicated, and an author who posts again is still one profile. Setup shows each keyword's yield ("Scanned 412 · Relevant 6"); switch off keywords that never yield.
7. Optional: lower `SALES0_SCRAPE_MAX_KEYWORDS_PER_RUN` in `.env` (e.g. 10) for a ~30-minute run; set `SALES0_TRIAGE_CONCURRENCY` or `SALES0_SCRAPE_MAX_POSTS_PER_KEYWORD` to tune. 
8. Stubs unchanged: Pipeline, Contacts, Competitors & Groups, Import, Outreach, Metrics and WhatsApp show "Coming in Phase N".

---

### Phase 2 — CRM Memory: Pipeline, Contacts, Timeline, Signals, Registries, Import, Shared Login

**Goal:** accepted enquiries become real Prospects (ONE per LinkedIn profile) that move New → Contacted → Follow-up 1 → Follow-up 2 → Final follow-up, convert to Leads only after contact AND a response (Meeting scheduled → Proposal sent → Won/Lost/No response) and then to Clients. Sending an approved email marks the prospect Contacted and schedules the follow-ups; a human reply to it opens the Lead. Shared contacts link to everything. Every change is on a timeline. Follow-ups due today are listed. Repeat posters and competitor mentions are flagged. **The team's two Google Sheets are synced into the CRM, one-way and READ-ONLY (the sheet is the source of truth; the app never writes to Google)**, on a 30-minute interval and on demand. Single posts can be pasted in and non-sheet CSVs imported. A shared-password login protects the app for VPS use.

**Capabilities (8):** [crm-pipeline](capabilities/crm-pipeline.md), [contacts](capabilities/contacts.md), [timeline-followups](capabilities/timeline-followups.md), [signals-flags](capabilities/signals-flags.md), [registries](capabilities/registries.md), [sheet-sync](capabilities/sheet-sync.md) (engine already built; Phase 2 adds the CRM repository, mapping, metrics, CLI/scheduler wiring and the Sync page), [sheet-import](capabilities/sheet-import.md) (manual paste + app-owned CSV import), [shared-login](capabilities/shared-login.md). Phase 2 also wires the CRM into the already-built Phase 3 outreach, Phase 4 digest/scheduler and Phase 5 reply tracking through events (`architecture.md` → Phase 2).

**Independent slices:**

> **Already built before Phase 2 (on this branch):** the sheet-sync engine (`services/sheetsync/**`, table `sheet_sync_state`, CLI `sync-sheets`, scheduler job `sheet_sync`), outreach drafting/approval/sending (Phase 3), the digest/scheduler/cost/suggestions (Phase 4), reply tracking with the `ReplyReceived` event (Phase 5). Phase 2 is the CRM that those were waiting for. All of them stay green.

**Independent slices** (file ownership is DISJOINT; the full path list and every shared-file edit is in `architecture.md` → Phase 2; the service signatures there are final, so every slice codes against them before S1 lands):

| Slice | Owns | Depends on | Gate-after |
|---|---|---|---|
| **S1 — Foundation** (2 steps: **step 0 wiring skeleton first, ~15 min**, then the rest) | `db/models/{enums_crm,crm,contacts,timeline,registries,sheetdata}.py` + `models/__init__.py`; `migrations/versions/p6_crm_5b2e7d14.py` (one migration: tables, FKs on `outreach_messages` via the four-step recipe, sheet columns, backfill, competitor seeds); `services/crm/**` except `digest_sections.py` (stages, actor, views, timeline, prospects, leads, clients, followups, flags, contacts, companies, registries, pipeline, hooks); `services/profiles.py::ensure_profile`; step-0 shared edits (`config.py`, `.env.example`, `web/app.py`, `services/events.py`, `services/inbox.py`, `services/outreach/messages.py`, `tests/conftest.py`, the placeholder modules); `tests/unit/crm/**`, `tests/integration/crm/**` (not `test_digest_sections.py`), `tests/integration/db/test_migration_p6_crm.py` | Phase 1-5 as built | — (others only need the CONTRACT) |
| **S2 — Sheet sync into the CRM** | `services/sheetsync/{sql_repository,mapping,status_map,metrics}.py`; edits to `sheetsync/{engine,repository,registry,__init__}.py`, `jobs/sheet_sync_job.py`, `cli.py`; `web/routes/sync.py`, `web/templates/sync/**`; `tests/unit/sheetsync/**` (extend), `tests/integration/sheetsync/**`, `tests/fixtures/sheets/**` | S1 contract (runtime needs S1's tables) | S1 for the integration tests |
| **S3 — Shared login** | `web/auth.py`, `web/routes/auth.py`, `web/templates/auth/**`, `web/middleware.py` (origin list), `web/templates/base.html` (Log out control), `tests/unit/test_auth_session.py`, `tests/integration/web/test_auth.py` | step 0 only (settings, wiring) | — |
| **S4 — CRM UI** | `web/routes/{pipeline,contacts,registries,importer}.py`; `web/templates/{pipeline,contacts,registries,importer}/**`; `web/context.py`, `web/routes/stubs.py`, `web/routes/outreach.py` (prospect prefill), `web/routes/inbox.py` (actor), `web/static/css/app.css`, `tests/integration/web/{test_pipeline_routes,test_contacts_routes,test_registries_routes,test_import_routes,test_shell,test_every_page_renders}.py` | S1 contract (views + services), S5 contract for the Import page | S1 for the route tests |
| **S5 — Import services + digest sections** | `services/importer/**`, `services/crm/digest_sections.py`, `tests/integration/importer/**`, `tests/integration/crm/test_digest_sections.py`, `tests/fixtures/import/**` | S1 contract; S2's `mapping.apply_record` contract (CSV import reuses it) | S1, S2 |
| **S6 — Journey, migration realism, live gate, README** | `tests/e2e/test_phase2_journey.py`, `tests/integration/db/test_migration_realistic.py`, `tests/support/crm_seed.py`, `README.md` (Phase 2 section) | all | all |

**Dependency order:** step 0 (S1) → { S1 rest, S2, S3, S4, S5 in parallel, each coding against the contract and polling for the upstream module before running its integration tests } → S6. Real build order for green integration tests: S1 models+migration → S1 services → S2 / S5 → S4. S3 is independent after step 0. Each placeholder is replaced wholesale by its owner; nobody edits a file owned by another slice (shared edits are listed in `architecture.md` → "Shared-file edits").

**Gate:**

```bash
# working directory: /Users/sai/Workspace/Code/sales0 ; every shell: unset VIRTUAL_ENV
uv run alembic upgrade head && uv run alembic heads && uv run alembic current   # ONE head: p6_crm_5b2e7d14 (head)
uv run ruff check src tests
# unit, integration and e2e run CONCURRENTLY: temp DBs, ephemeral ports (integration), 8792 (Phase 2 e2e), 8767 (boot); never 8765
uv run pytest tests/unit -q
uv run pytest tests/integration -q          # real Haiku + SQLite; includes the whole Phase 1-5 suite (regression) and the sheet no-write guards
uv run pytest tests/e2e -q                  # live server + headless Chromium + real Haiku; includes test_phase2_journey.py
# boot gate (temp DB + data dir, live mode, password set) - launch with the terminal tool's background mechanism, record the PID, kill ONLY that PID:
SALES0_PORT=8767 SALES0_APP_PASSWORD=gate-pass SALES0_DATABASE_URL=sqlite:///<scratch>/boot.db SALES0_DATA_DIR=<scratch>/boot uv run python -m sales0
curl -s -o /dev/null -w '%{http_code} %{redirect_url}\n' http://127.0.0.1:8767/inbox   # 303 http://127.0.0.1:8767/login?next=%2Finbox
curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8767/api/health               # 200
# LIVE, read-only, counts only (never inside pytest):
uv run python -m sales0.cli sync-sheets --dry-run --memory      # per-tab rows / parse errors; Active Enquiries rows > 0
SALES0_DATABASE_URL=sqlite:///<scratch>/live.db SALES0_DATA_DIR=<scratch>/live uv run alembic upgrade head
SALES0_DATABASE_URL=sqlite:///<scratch>/live.db SALES0_DATA_DIR=<scratch>/live uv run python -m sales0.cli sync-sheets      # twice; 2nd run: 0 added/updated/removed
SALES0_DATABASE_URL=sqlite:///<scratch>/live.db SALES0_DATA_DIR=<scratch>/live uv run python -m sales0.cli crm-counts
```

**Success criteria (Phase 2, testable):**
- [ ] Accepting two enquiries from one LinkedIn author gives ONE prospect (`linkedin_profiles.tracked = 1`), both enquiries linked, timeline `created` + 2 `enquiry_linked`.
- [ ] A SENT outreach message moves its prospect to Contacted and creates reminders at +3 / +7 / +14 days (Settings-driven); an unsent draft changes nothing.
- [ ] A human `interested` / `question` / `not_now` reply to a contacted prospect creates Lead · Meeting scheduled; `unsubscribe` sets `no_follow_up` and creates no lead; an auto-reply or bounce creates none; a reply to a never-contacted prospect creates none.
- [ ] Won creates an active Client; Lost / No response sets `linkedin_profiles.tracked = false`.
- [ ] Sync twice = 0 changes; a sheet edit changes only sheet-owned columns; CRM notes, flags, stage and timeline survive; removal is soft; no write to Google is possible.
- [ ] With `SALES0_APP_PASSWORD` set every page except `/login`, `/api/health`, `/static` redirects to `/login`; unset = open.
- [ ] The migration upgrades a realistic p5-head DB with no row lost, `foreign_key_check` clean.

**How the user tests it:** set `SALES0_APP_PASSWORD` in `.env`, restart, and log in. Open **Sync** and press **Sync now**: the per-tab counts appear and the sheet's prospects, competitors and groups show up in Pipeline / Competitors & Groups, marked "Synced from sheet". Accept an enquiry in the Inbox: it appears in **Pipeline** as New. Press **Draft email** on it, approve and send it (Outreach, as before): the prospect becomes **Contacted** and the three follow-ups appear on its page; set one for today and it shows under **Due today**. When the prospect replies "interested" (or you press **Response received**), convert it to a **Lead**, move it to Proposal sent and Won: it becomes a **Client**. The timeline shows every step with timestamps. A repeat poster shows "Repeat poster ×3". Contacts: search, tag, merge two duplicates. Import a CSV of legacy clients; paste a single post. Metrics and WhatsApp are still stubs. Nothing you do in sales0 changes your Google Sheets.

---

### Phase 3 — Research + Outreach: Profile Shortlisting, Company Research Agent, Approved Email Outreach

**Goal:** the sales person shortlists people from LinkedIn profiles (outreach prospects). The research agent looks up a company's website and LinkedIn page and writes a short brief. sales0 drafts a personalised email from the offering's template, attaches the matching deck, and sends it from the team's Gmail only after a human approves that exact message.

**Capabilities (3):** [profile-outreach-discovery](capabilities/profile-outreach-discovery.md), [company-research](capabilities/company-research.md), [email-outreach](capabilities/email-outreach.md).

**Slices:** 3A data + migration `0005_phase3_outreach` (`db/models/outreach.py`); 3B profile scraper (built as `src/sales0/scraper/profile_watch.py` and `services/profiles.py`); 3C research ReAct agent (`src/sales0/agent/research/**`, `prompts/research_*.md`); 3D Gmail adapter + OAuth (`src/sales0/integrations/gmail/**`); 3E templates/decks/approval services (`src/sales0/services/outreach/**`); 3F Outreach UI (`web/routes/outreach.py`, `web/templates/outreach/**`); 3G E2E + README. Dependencies: 3B, 3C and 3D are independent. 3E depends on 3A and 3D. 3F depends on 3E. 3G depends on all.

**Gate:** `uv run alembic upgrade head && uv run alembic current` (shows `0005_phase3_outreach (head)`), then `uv run pytest tests -q`. The suite includes:

- a real Gmail `drafts.create` + `drafts.delete` against the team account, using `data/google_token.json` from a one-time `uv run python -m sales0.cli google-auth`;
- the real Haiku research loop against the fixture company site.

**How the user tests it:** run `uv run python -m sales0.cli google-auth` once. Then: research a prospect's company, draft an email for it, review it, attach a deck, approve it, and see it in Gmail Sent. A draft that is not approved is never sent.

---

### Phase 4 — Metrics + Automation: Weekly Dashboard, Cost View, Scheduling + Digest, Proactive Suggestions

**Goal:** the founder's Weekly and Secondary sheets are produced automatically per ISO week, with per-source figures against targets, funnel conversion and keyword yield. A cost view breaks spend down by feature. Scrape runs are scheduled within the safety caps. A daily digest and proactive suggestions (new keywords, old prospects to re-engage) appear.

**Capabilities (4):** [metrics-dashboard](capabilities/metrics-dashboard.md), [cost-view](capabilities/cost-view.md), [scheduling-digest](capabilities/scheduling-digest.md), [proactive-suggestions](capabilities/proactive-suggestions.md).

**Slices:** 4A metrics queries (`src/sales0/services/metrics/**`); 4B cost view (`src/sales0/services/costs_report.py`); 4C scheduler (`src/sales0/jobs/scheduler.py`); 4D digest + suggestions agent (`src/sales0/agent/suggest/**`, `prompts/suggest_*.md`); 4E dashboard UI (`web/routes/metrics.py`, `web/templates/metrics/**`); 4F E2E + README. Dependencies: 4A–4D are independent. 4E depends on 4A and 4B.

**Gate:** `uv run alembic upgrade head && uv run alembic current` (shows `0006_phase4_metrics (head)`), then `uv run pytest tests -q`. The metrics tests use a seeded fixture of ≥300 enquiries spread over 6 ISO weeks and assert the exact computed weekly counts.

**How the user tests it:** open Metrics and compare this week's numbers against what you did. Then enable the schedule and see the next run time. Read the digest.

---

### Phase 5 — WhatsApp Ingestion + Per-User Accounts + Reply Tracking

> **Status (Phase 5 build):** per-user accounts and reply tracking are BUILT; **WhatsApp ingestion is DEFERRED by the user** (slices 5A/5B are not part of this build; the nav stub stays). Accounts differ from the plan below: team members ARE the users (no separate `users` service), migration `p7_accounts_a1d4c6e8`, code in `services/team/accounts.py` and `web/routes/users.py`.

**Goal:** enquiries arrive from 10–30 WhatsApp groups through a linked-device bot and go through the same dedupe and triage. Each team member has their own login and is credited on the records they act on. Email replies are detected and move Leads forward.

**Capabilities (3):** [whatsapp-ingest](capabilities/whatsapp-ingest.md), [per-user-accounts](capabilities/per-user-accounts.md), [reply-tracking](capabilities/reply-tracking.md).

**Slices:** 5A WhatsApp bridge, a Node sidecar under `whatsapp-bridge/` that posts to `/api/ingest/whatsapp` (assumed in architecture); 5B ingest endpoint + group config (not built, WhatsApp was deferred); 5C accounts (built as `src/sales0/services/team/accounts.py`, `web/routes/users.py`, migration `p7_accounts_a1d4c6e8`); 5D Gmail reply poller (`src/sales0/jobs/reply_poller.py`); 5E E2E + README. 5A and 5B share the HTTP contract only.

**Gate:** `uv run alembic upgrade head && uv run alembic current` (shows `0007_phase5_users (head)`), then `uv run pytest tests -q` and `npm --prefix whatsapp-bridge test`.

**How the user tests it:** link WhatsApp by scanning the QR code, and messages from a selected group appear in the inbox. Each user logs in separately and sees their own name on the timeline. A reply to a sent email shows on the Lead.

---

### Phase SMA-todo-round-20261209 — Role edit on person page, merge offerings, follow-ups survive re-open, flowing emails, enquiry owner filter

**Goal:** five independent fixes the team can test in one sitting:
- (SMA-134) a person's role at a company is changed on the person's page, and the company page shows it read-only;
- (SMA-139) an admin merges duplicate offerings into one, and everything follows;
- (SMA-166) re-opening a closed company / prospect / lead brings back the follow-ups the close cancelled, overdue where due;
- (SMA-170) outgoing emails flow as paragraphs in the recipient's mail client;
- (SMA-172) the Enquiry pipeline filters by company owner.

**Capabilities (spec):**
- [domain-model](capabilities/domain-model.md) → *A person's role at a company…* (SMA-134) and *Enquiry pipeline: filter by company owner* (SMA-172);
- [search-setup](capabilities/search-setup.md) → *Merge offerings* (SMA-139);
- [timeline-followups](capabilities/timeline-followups.md) → *Re-opening restores…* (SMA-166);
- [email-outreach](capabilities/email-outreach.md) → *Flowing paragraphs* (SMA-170).

Screens are in `ui.md`, routes in `api.md`, and the offering reference list in `data.md`.

**Migration: none.** Every slice works on existing tables and constraints. The Alembic head stays `q36_meetings_5f1c7a93`, and no slice may add a revision.
> **Assumed:** a new timeline kind or `status_history` entity type would need a CHECK rebuild. The slices reuse `follow_up_added` (with `data.restored`) and a structured log event instead.

**AI-native lens:** no change to `agent.md`. None of the five is an AI capability: they are a form move, a deterministic data merge, a state-restore rule, MIME rendering and a query filter. The merge's only AI touchpoint is that the next triage prompt lists the merged catalogue, which it already reads live.

**Independent slices (all five fan out at once; file ownership is disjoint).** A slice may *read* any file but may *edit* only the files it owns. If a slice's change breaks a test in a file it does not own, it stops and reports the failing test id to the orchestrator; it does not edit that file. No slice edits `src/sales0/web/static/css/app.css`: use existing classes. Shared modules that no slice may edit: `web/app.py`, `web/context.py`, `web/acting.py`, `web/offering_filter.py`, `db/models/**`, `migrations/**`.

| Slice | Issue | Owns (edit rights; new files marked *new*) | Migration |
|---|---|---|---|
| **R1 — Role on person page** | SMA-134 | `src/sales0/web/routes/contacts.py` (new route `POST /contacts/{contact_id}/companies/{company_id}/role`, plus `roles_by_company` and `person_role_labels` in the contact page context), `src/sales0/web/templates/contacts/detail.html` (`#contact-roles` card), `src/sales0/web/routes/company.py` (delete the `person_role` route only; keep `person_role_labels` for Add person), `src/sales0/web/templates/pipeline/company.html` (People: remove the role form, add the read-only badge / "Role not set" and the `a.role-edit-link`), `tests/integration/web/test_pipeline_routes.py` (only `test_people_roles_and_add_person`: post to the new route), `tests/integration/web/test_contacts_routes.py`, `tests/integration/web/test_company_contacts_and_post_links.py` (only if they break), *new* `tests/integration/web/test_contact_role_edit.py` | no |
| **R2 — Merge offerings** | SMA-139 | `src/sales0/services/offerings.py` (`merge_preview`, `merge_offerings`, `MergeResult`), `src/sales0/services/criteria.py` (add the public `snapshot(db, *, actor_member_id, note, now) -> int` wrapping `_snapshot`, and `dedupe_offering_rules(db, offering_id) -> int`), `src/sales0/web/routes/setup.py` (`POST /setup/offerings/merge/preview`, `POST /setup/offerings/merge`, both `Depends(require_admin)`; the cookie re-set calls the existing `sales0.web.cookies.set_cookie` with `offering_filter.COOKIE_NAME` / `COOKIE_MAX_AGE`, imported read-only), `src/sales0/web/templates/setup/offerings.html` (include the card), *new* `src/sales0/web/templates/setup/_offering_merge.html`, *new* `src/sales0/web/templates/setup/_offering_merge_confirm.html`, `tests/integration/services/test_offerings_service.py` and `tests/integration/web/test_setup_routes.py` (only if they break), *new* `tests/integration/services/test_offerings_merge.py`, *new* `tests/integration/web/test_setup_offerings_merge.py`, *new* `tests/e2e/test_offerings_merge_journey.py` | no |
| **R3 — Follow-ups survive re-open** | SMA-166 | `src/sales0/services/crm/followups.py` (`restore_cancelled`), `src/sales0/services/crm/prospects.py` (`reopen`), `src/sales0/services/crm/leads.py` (`move_stage`, closed→open), `src/sales0/services/crm/lifecycle.py` (`reopen` company-only branch, `_restart_as_new` fresh-row branch; must not touch `set_person_role` / `person_roles`, which R1 calls unchanged), `tests/integration/crm/test_followups.py`, `tests/integration/crm/test_company_lifecycle.py` and `tests/integration/crm/test_pipeline_paths.py` (only if they break), *new* `tests/integration/crm/test_followups_restore.py` | no |
| **R4 — Flowing emails** | SMA-170 | `src/sales0/integrations/gmail/mime.py` (`text_to_html`, `build_message` with an explicit QP plain part and the derived HTML alternative, `parse_raw` derived-HTML detection; `content_sha256` **unchanged**), `tests/unit/gmail/test_mime.py`, `tests/unit/gmail/test_client_fake.py`, `tests/unit/gmail/test_client_real.py`, `tests/integration/outreach/test_message_state_machine.py`, `tests/integration/outreach/test_attachments_and_recipients.py`, `tests/integration/outreach/test_web_outreach.py`, `tests/integration/outreach/test_followup_drafts.py`, `tests/integration/digest/test_digest_gmail_draft.py` and `tests/e2e/test_outreach_journey.py` (all only if they assert the old single-part shape), *new* `tests/unit/gmail/test_mime_html.py`, *new* `tests/integration/outreach/test_email_html_alternative.py` | no |
| **R5 — Enquiry owner filter** | SMA-172 | `src/sales0/web/routes/pipeline.py` (`_normalise` adds `owner`; `_pipeline_ctx` passes `owner_filter` and `owner_options`), `src/sales0/services/crm/company_pipeline.py` (`enquiry_board(..., owner: int \| Literal["none"] \| None = None)`), `src/sales0/web/templates/pipeline/page.html` (`#f-owner` on the Enquiries tab), `tests/integration/web/test_pipeline_tabs.py` (only if it breaks), *new* `tests/integration/web/test_pipeline_owner_filter.py` | no |

**Dependencies:** none between slices.
- R1 and R3 both live in the CRM layer, but R1 only *calls* `lifecycle.set_person_role` and `lifecycle.person_roles` (existing, unchanged), and R3 owns `lifecycle.py`.
- R2 and R5 both read offerings (`list_offerings`), and neither changes its signature.
- R4 needs nothing from `services/outreach/**`: `messages._build_content` keeps passing `html_body=None`, and the HTML is derived inside `build_message`.

**Gate (run each line separately, from `/Users/sai/workspace/code/sales0`; real keys from `.env`; the default `addopts` already deselects `eval`):**

```bash
uv sync
uv run alembic upgrade head
uv run alembic current                 # must print: q36_meetings_5f1c7a93 (head)  (unchanged: no migration this round)
uv run pytest tests/unit -q
uv run pytest tests/integration -q     # SQLite engine; includes the real-Haiku (llm) tests
uv run pytest tests/e2e -q             # live server + headless Chromium + real Haiku
# production engine (hosted runs PostgreSQL): when a PG URL is available, the two SQL-heavy slices also pass on it
SALES0_TEST_POSTGRES_URL="$SALES0_TEST_POSTGRES_URL" uv run pytest tests/integration/services/test_offerings_merge.py tests/integration/crm/test_followups_restore.py tests/integration/web/test_pipeline_owner_filter.py -q
```

Per-slice fast loops (a slice is done when its own command is green *and* the three suite lines above are green):
- R1 `uv run pytest tests/integration/web/test_contact_role_edit.py tests/integration/web/test_pipeline_routes.py -q`
- R2 `uv run pytest tests/integration/services/test_offerings_merge.py tests/integration/web/test_setup_offerings_merge.py tests/e2e/test_offerings_merge_journey.py -q`
- R3 `uv run pytest tests/integration/crm/test_followups_restore.py tests/integration/crm -q`
- R4 `uv run pytest tests/unit/gmail tests/integration/outreach/test_email_html_alternative.py tests/integration/outreach -q`
- R5 `uv run pytest tests/integration/web/test_pipeline_owner_filter.py tests/integration/web/test_pipeline_tabs.py -q`

The tests assert the capability success criteria named above: computed values and rendered content, not status codes alone. R2's e2e walks Setup → Offerings → tick two → Review merge → the confirm card shows the counts → Merge → the list no longer shows the source, and the Inbox offering select lists the target.

**How the user tests it (handoff seed):** start `uv run python -m sales0` and log in as an admin.

1. **R1 (SMA-134).** Open a company with people (**Companies** → a company). In **People** each person shows their role as a badge with **Change role**, and there is no role dropdown any more. Click **Change role**. On the person's page, the **Roles** card lists each company they belong to. Pick "Influencer" (or type "Procurement lead") and **Save role**. Go back to the company: the badge shows the new role. A person at two companies has two rows, and changing one leaves the other alone.
2. **R2 (SMA-139).** **Setup → Offerings → Merge offerings**. Tick two offerings (for example a duplicate pair), choose **Merge into** one of them (or **A new offering** with a name), and press **Review merge**. Check the counts (enquiries, keywords, rules, company tags, templates, decks), then press **Merge**. The merged-away offering is gone from Setup, the Inbox offering select, the header offering filter, Keywords and Companies. Its enquiries, keywords and company tags now show the surviving offering. A non-admin sees no working Merge (403).
3. **R3 (SMA-166).** On a prospect with follow-ups (Log contact creates three), close the company (**… → Close → Not interested**). The follow-ups disappear. Press **Reopen**. They are back with their original dates, and any whose date has passed are red under **Overdue** in the Due panel. The timeline says "N follow-up(s) restored (reopened)". A follow-up you had marked done stays done. One cancelled earlier by **Response received** stays cancelled.
4. **R4 (SMA-170).** Draft an outreach email to **your own address** with a long first paragraph and a 3-line signature, attach a deck, approve and send. In Gmail (web and phone), the paragraph wraps to the window width with no breaks mid-sentence, the signature lines stay on separate lines, links are clickable, and the deck is attached. "Show original" shows `multipart/alternative` with text/plain and text/html. Also run **Digest → Draft to Gmail** and check the draft reads the same way.
5. **R5 (SMA-172).** **Pipeline → Enquiry pipeline**. Set **Owner** to a team member: only enquiries of companies they own remain, with counts per column. Choose **Unassigned** to see the enquiries nobody owns. Combine it with Priority or Search. Change one card's status: the page comes back still filtered (`owner=` is in the URL). The tab counts do not change with the owner filter.

No surface this round is a stub.

---

### Phase SMA-round-20261216 — Pasted text keeps its line breaks; choose Google account at login

**Goal:** two independent fixes the team can test in one sitting:
- (SMA-230) text typed or pasted into a follow-up or other free-form field keeps its line and paragraph breaks, both after saving and when it is shown again;
- (SMA-229) every **Sign in with Google** asks Zer0 for Google's account chooser (`prompt=select_account`), so someone with several Google accounts picks the right one.

**Capabilities (spec):**
- [ui](ui.md) → *Free-form text keeps its line breaks* (SMA-230: the rule, the field list and what stays one line), and [timeline-followups](capabilities/timeline-followups.md) → *Line breaks are kept* plus its SMA-230 success criterion;
- [per-user-accounts](capabilities/per-user-accounts.md) → *Choose the Google account* (SMA-229), with the route in `api.md` (`GET /auth/zer0/start`) and the parameter list in `docs/zer0-identity.md` → B. Web sign-in.

**Migration: none.** Both slices work on existing columns, and every text column involved already stores newlines. The Alembic head stays `q42_li_connections_5d9a3f61`, and no slice may add a revision.

**AI-native lens:** no change to `agent.md`. Neither issue is an AI capability: one is rendering and input hygiene, the other is one OIDC parameter. AI prompts, digests, MCP summaries and card previews may still flatten text to one line on purpose (`agent/guards.one_line`, `services/analytics._clip`, `mcp/tools._clip`). They are left alone.

**Independent slices (both fan out at once; file ownership is disjoint).** A slice may *read* any file but may *edit* only the files it owns. If a slice's change breaks a test in a file it does not own, it stops and reports the failing test id to the orchestrator; it does not edit that file. Neither slice edits `src/sales0/web/static/css/app.css`: S1 uses the existing `.pre-wrap` class (`white-space: pre-wrap; overflow-wrap: break-word`). Shared modules that no slice may edit: `web/app.py`, `web/context.py`, `db/models/**`, `migrations/**`, `integrations/gmail/mime.py`.

| Slice | Issue | Owns (edit rights; new files marked *new*) | Migration |
|---|---|---|---|
| **S1 — Free-form text keeps its line breaks** | SMA-230 | **Templates (display: add `class="pre-wrap"` to the element holding the saved text; inputs are already `<textarea>`):** `src/sales0/web/templates/pipeline/_followups.html` (History entry `{{ e.note }}`, the review note `.fs-rnote` `{{ r.review_note }}`; the one-line `next_text` inputs and `{{ r.text }}` title stay as they are), `src/sales0/web/templates/home/page.html` (`.fu-review` `{{ f.review_request }}`, follow-up `{{ f.note }}`), `src/sales0/web/templates/keywords/_results.html` (offering `{{ o.description }}`, rule `{{ r.text }}`), `src/sales0/web/templates/setup/_offering_row.html` (`{{ offering.description }}`), `src/sales0/web/templates/criteria/page.html` (rule cell `{{ r.text }}`); any other template under `src/sales0/web/templates/**` found to show a field from the `ui.md` list without a pre-wrap class. Already correct, verify only: `pipeline/_macros.html` and `_notes.html` / `_summary.html` (`.timeline__text`), `pipeline/_timeline.html` (`.notes-item__body`), `pipeline/_meetings.html` and `pipeline/enquiry_page.html` (`.pre-wrap`), `contacts/company.html`, `contacts/detail.html`, `registries/competitor.html` (`.timeline__text`), `outreach/message.html` and `outreach/_preview.html` (`.mail-body`). **Server (stop collapsing inner whitespace; CRLF→LF + outer trim only):** `src/sales0/services/crm/followups.py` (`request_review` text and `review` note: replace `" ".join(x.split())`), `src/sales0/services/crm/followup_log.py` (the `FollowUpExtraction._text` validator keeps collapsing `date`, `contact`, `remind_on`, `remind_note`, but `notes` keeps its newlines), `src/sales0/services/crm/followup_flow.py` (`add_review`: CRLF→LF; `_plan`'s one-line `next_text` collapse stays), and CRLF→LF on the notes lines only of `src/sales0/services/crm/meetings.py` (`_clean` notes / transcript), `src/sales0/services/crm/companies.py` (`update` notes), `src/sales0/services/crm/contacts.py` (`update` notes), `src/sales0/services/crm/registries.py` (competitor / group notes), `src/sales0/services/crm/enquiry_edit.py` (`_clean`, `notes` branch). **Tests:** *new* `tests/integration/web/test_free_text_line_breaks.py`, *new* `tests/e2e/test_followup_line_breaks.py`; `tests/integration/crm/test_followups.py` and `tests/integration/web/test_followup_section.py` only if they assert the old collapsed text | no |
| **S2 — Choose Google account at login** | SMA-229 | `src/sales0/web/routes/zer0_auth.py` (`zer0_start`: add `"prompt": "select_account"` to `params`; nothing else, and no other Zer0 call gets `prompt`), `tests/integration/web/test_zer0_login.py` (assert the parameter), `tests/support/fake_zer0.py` (only if needed, e.g. to record or check `prompt`; its `authorize` must keep accepting a URL without it), `tests/e2e/test_phase2_journey.py` and `tests/e2e/test_offerings_merge_journey.py` (only if they break) | no |

**Dependencies:** none between slices. S1 touches no auth code and S2 touches no template or CRM service. SMA-170's MIME building is unchanged. S1 only makes sure outreach bodies reach `build_message` with their newlines (they already do: `outreach/message.html` uses a `<textarea>` and `messages.py` does not collapse the body).

> **Assumed:** a server-side CRLF→LF on the strip-only notes paths is part of S1 even though browsers render CRLF fine, because `ui.md` fixes one stored form (LF) for every free-form field. A small private helper per file, or the existing `.replace("\r\n", "\n").strip()` idiom from `services/crm/notes.py`, is enough. No shared helper module is added.
> **Assumed:** the one-line follow-up "What to do next" (`next_text`, max 300), custom discard reasons, the suppression note, the tracked-person note and group *Details* are short one-line fields and stay `<input>`.

**Gate (run each line separately, from `/Users/sai/workspace/code/sales0`; real keys from `.env`; the default `addopts` already deselects `eval`):**

```bash
uv sync
uv run alembic upgrade head
uv run alembic current                 # must print: q42_li_connections_5d9a3f61 (head)  (unchanged: no migration this round)
uv run pytest tests/unit -q -n 8
uv run pytest tests/integration -q -n 8
uv run pytest tests/e2e -q             # live server + headless Chromium
```

Per-slice fast loops (a slice is done when its own command is green *and* the three suite lines above are green):
- S1 `uv run pytest tests/integration/web/test_free_text_line_breaks.py tests/integration/web/test_followup_section.py tests/integration/crm -q` and `uv run pytest tests/e2e/test_followup_line_breaks.py -q`
- S2 `uv run pytest tests/integration/web/test_zer0_login.py tests/integration/web/test_auth.py -q`

What the tests assert:
- **S1 integration** (`test_free_text_line_breaks.py`): POST a New follow-up whose "What happened" is `"Line one\r\nLine two\r\n\r\nSecond paragraph"`. The stored `follow_up_notes.notes` is `"Line one\nLine two\n\nSecond paragraph"`, and the company page HTML contains that exact text (autoescaped, no `<br>`) inside an element whose class list has `pre-wrap`. The same round trip covers a review note (`/followups/{id}/add-review` and `followups.review`, inner double spaces and newlines kept), a pipeline / timeline note, meeting notes, company notes and contact notes. A one-line `next_text` with a newline is still saved as one line.
- **S1 e2e** (`test_followup_line_breaks.py`): in headless Chromium on the company page, open **+ New follow-up**, fill "What happened" with three lines (one blank), save. The History entry's computed `white-space` is `pre-wrap`, its `innerText` equals the typed text, and its rendered height is greater than one line's height.
- **S2** (`test_zer0_login.py`): `GET /auth/zer0/start` answers 303, and `parse_qs(urlsplit(location).query)["prompt"] == ["select_account"]`. The other parameters are unchanged, and the full fake-Zer0 callback round trip still signs in. No other request to the fake Zer0 (token, JWKS, discovery) carries `prompt`.

**How the user tests it (handoff seed):** start `uv run python -m sales0` and sign in.

1. **S1 (SMA-230).** Open a company (**Pipeline** → a company). Press **+ New follow-up** and paste a few paragraphs into **What happened**, for example a WhatsApp chat or an e-mail with a signature. Save. In **History** the entry shows the same lines and blank lines as you pasted, and long lines wrap inside the card. Do the same with **Add review** on a follow-up in review, a note on the timeline, meeting notes, the company's notes and a person's notes. Reload each page: the breaks are still there. Draft an outreach e-mail with paragraphs. The draft page shows them, and the sent e-mail still flows as paragraphs (SMA-170). The "What to do next" box is still a single line.
2. **S2 (SMA-229).** Log out, then press **Sign in with Google**. The address Zer0 receives contains `prompt=select_account` (check it in the browser's address bar or Network tab). Until Zer0 ships its side, sign-in works exactly as before. After Zer0 honours `prompt`, Google shows its account chooser every time, even when the browser is already signed in to one Google account.

No surface this round is a stub.

---

### Phase scraper0 backend (SMA-187 Phase 4) — read LinkedIn through the person's scraper0 runner

**Goal:** an admin switches one LinkedIn account to "scraper0 runner" in Setup, presses **Check scraper0** and sees the
runner online and signed in, then **Run now** finds and triages posts exactly as a browser run does, a prospect-watch
run reads tracked profiles, and **Research** fetches the company page, all through scraper0, locally and on the hosted
app; every other account (and every account by default) keeps reading with the browser, unchanged.

**Capabilities (spec):** [scraper0-backend](capabilities/scraper0-backend.md) (keyword discovery via `search_posts`,
prospect watch via `recent_activity`, company page via `company_page_text`, the hosted step driver, the Setup row).
Binding wire contract: `/Users/sai/workspace/code/web-scraper/spec/sales0-integration.md` (read only). Design:
`architecture.md` → `## scraper0 backend (SMA-187 Phase 4)`; schema `data.md` → `## scraper0 backend (q44)`; routes
`api.md` → `## scraper0 backend`; hooks `ui.md` → Test hooks.

**Migration:** `q44_scraper0_6b1e9d27` (`down_revision = "q43_drop_gmail_3e8f1a5c"`): seven in-place columns and the
leaf table `scraper0_run_state`; no rebuild of a referenced table.

**AI-native lens:** no change to `agent.md`. Triage, its prompt and its few-shot are untouched; scraper0 changes only
where the page is read. No AI is added (scraper0 itself runs zero AI, contract P3.14).

**Independent slices (all seven fan out at once; file ownership is disjoint).** A slice may *read* any file but may
*edit* only the files it owns. A dependency below means "codes against the signatures in `architecture.md` and finishes
its tests after that slice lands"; nobody waits to start. If a slice's change breaks a test in a file it does not own,
it stops and reports the failing test id; it does not edit that file. No slice edits `src/sales0/web/static/css/app.css`,
`tests/conftest.py`, `pyproject.toml` or `uv.lock` (httpx is already a dependency; no new package).

| Slice | Owns (edit rights; new files marked *new*) | Depends on |
|---|---|---|
| **A — Data, settings, account gates** | `src/sales0/db/models/enums.py` (`LINKEDIN_READ_BACKENDS`, `SCRAPER0_RUN_KINDS`, `SCRAPER0_PHASES`), `src/sales0/db/models/linkedin.py` (4 columns), `src/sales0/db/models/research.py` (`WorkerTask` 3 columns), *new* `src/sales0/db/models/scraper0.py` (`Scraper0RunState`), `src/sales0/db/models/__init__.py` (export), *new* `migrations/versions/q44_scraper0_6b1e9d27.py`, `src/sales0/config.py` (the eleven settings + validators + properties), `src/sales0/envdocs.py` (`HELP` entries), `README.md` (the env-docs block only, regenerated with `env-docs --write`), `.env.example` (the scraper0 block), `src/sales0/services/linkedin_accounts.py` (view fields, `read_backend_of`, `set_read_backend`, `scraper0_run_as`, `note_scraper0_cooldown`, `scraper0_account_ids`), `src/sales0/services/runs.py` (`_check` gates, `safety_cooldown_until`, `start_run` queue text), `src/sales0/services/session.py` (backend-aware messages), *new* `tests/integration/db/test_migration_q44_scraper0.py`, *new* `tests/unit/test_scraper0_settings.py`, *new* `tests/integration/services/test_linkedin_accounts_scraper0.py`, *new* `tests/integration/services/test_runs_scraper0_gates.py`; `tests/unit/docs/test_env_docs.py` only if it breaks | none |
| **B — scraper0 client + adapters** | *new* `src/sales0/scraper/scraper0_client.py`, *new* `src/sales0/scraper/scraper0_adapt.py`, `src/sales0/scraper/errors.py` (`BackendUnavailable`, `RunnerLost`, `partial`, `SessionMissing(message=)`), *new* `tests/support/fake_scraper0.py`, *new* `tests/fixtures/scraper0/` (one synthetic JSON answer per contract row), *new* `tests/unit/scraper/test_scraper0_client.py`, *new* `tests/unit/scraper/test_scraper0_adapt.py`, *new* `tests/unit/scraper/test_scraper0_reactions.py`; `tests/unit/scraper/test_errors_and_types.py` only if it breaks | none (reads A's setting names from the spec; its tests build the client with explicit arguments) |
| **C — Local backend, seam, jobs** | *new* `src/sales0/scraper/scraper0_backend.py` (`Scraper0Searcher`), *new* `src/sales0/services/read_backend.py`, `src/sales0/jobs/discovery_job.py` (factory via the seam, partial ingest, `BackendUnavailable`, backend-aware not-logged-in text), `src/sales0/jobs/watch_job.py` (factory via the seam, the `_WatchRun` split, `finalise_watch`, partial ingest, `RunnerLost`), *new* `tests/unit/scraper/test_scraper0_searcher.py`, *new* `tests/integration/jobs/test_discovery_scraper0.py`, *new* `tests/integration/jobs/test_watch_scraper0.py`; `tests/integration/jobs/test_discovery_job_logic.py`, `tests/integration/jobs/test_discovery_fixture_run.py` and the existing watch job tests only if they break | A (columns, `linkedin_accounts.*`), B (client, adapters, errors) |
| **D — Hosted step driver** | *new* `src/sales0/services/scraper0_driver.py`, `src/sales0/services/worker_service.py` (`claim_run(db, run_id, *, worker_name, now) -> ScrapeRun \| None` with the conditional UPDATE; `claim` skips scraper0-account and watch runs; `reap_stale` split; `end_run_plain` = today's `_end_plain` made public; `SCRAPER0_LOST_MESSAGE`), `src/sales0/services/tracked_profiles.py` (`start_watch_run` hosted queueing for a scraper0 account, queue text), *new* `tests/integration/worker/test_scraper0_driver_discovery.py`, *new* `tests/integration/worker/test_scraper0_driver_watch.py`, *new* `tests/integration/worker/test_scraper0_driver_lease_stop_stale.py`, *new* `tests/integration/worker/test_laptop_claim_skips_scraper0.py`; `tests/integration/worker/test_worker_roundtrip.py` only if it breaks | A, B, C (`read_backend`, the `_WatchRun` split, `finalise_watch`), E (`advance_scraper0_task`, `pending_scraper0_tasks`) |
| **E — Company page through scraper0** | `src/sales0/services/research/linkedin_page.py` (`advance_scraper0_task`, `pending_scraper0_tasks`, `queue_for_prospect` / `status_for` / `claim_next` / `_message` scraper0 paths), *new* `tests/integration/research/test_company_page_scraper0.py`; `tests/integration/research/test_company_page_task.py` only if it breaks | A, B; C (`read_backend.scraper0_client`, `backend_of`) |
| **F — Web** | *new* `src/sales0/web/routes/scraper0.py` (four routes), `src/sales0/web/app.py` (include the router; nothing else), `src/sales0/web/routes/setup.py` (`_accounts_ctx` passes `scraper0_configured`; nothing else), `src/sales0/web/routes/runs.py` (`_panel_ctx` adds `scraper0_run` = driver-owned + email; nothing else), `src/sales0/web/routes/schedule.py` (the hosted watch guard), `src/sales0/web/templates/setup/_linkedin_accounts.html`, *new* `src/sales0/web/templates/setup/_scraper0_status.html`, `src/sales0/web/templates/runs/_panel.html`, *new* `src/sales0/services/scraper0_status.py`, *new* `tests/integration/web/test_scraper0_setup.py`, *new* `tests/integration/web/test_scraper0_advance_routes.py`, `tests/integration/web/test_every_page_renders.py` (add the "a scraper0 account" and "a driver-owned active run" states only) | A, B; D (`advance_due`); C (`read_backend`) |
| **G — CLI live check + runbook** | `src/sales0/cli.py` (`scraper0-check --account ID [--keyword PHRASE \| --profile SLUG \| --company SLUG]`: prints the runner line, then at most ONE read, counts only: posts, new-to-pass, page loads, stop reason; never a write), *new* `docs/scraper0.md` (configure, pair, check, switch, switch back, hosted notes, the contract gaps), *new* `tests/unit/test_cli_scraper0_check.py` (fake transport) | B, C |

**Shared files no slice edits:** `src/sales0/worker/**` (the laptop worker is unchanged), `src/sales0/scraper/search.py`,
`profile_watch.py`, `company_page.py`, `permalink.py`, `variants.py`, `types.py` (`StopReason` already has
`page_budget`), `src/sales0/web/context.py`, `src/sales0/web/templates/pipeline/_research.html` (its existing
`li_status.detail` carries the new wording).

**Gate** (each line separately, from `/Users/sai/workspace/code/sales0`; `.env` real keys as for every phase; no test
touches the network, LinkedIn or a real scraper0; never `data/sales0.db`):

```bash
uv sync
uv run ruff check
Q44_DB="sqlite:///$(mktemp -d)/q44.db"
SALES0_DATABASE_URL="$Q44_DB" uv run alembic upgrade head
SALES0_DATABASE_URL="$Q44_DB" uv run alembic current        # must print: q45_s0_unreach_4c7a2e91 (head)
SALES0_DATABASE_URL="$Q44_DB" uv run alembic check          # no drift between models and migrations
uv run python -m sales0.cli env-docs --check README.md
uv run pytest tests/unit -q -n auto
uv run pytest tests/integration/db/test_migration_q44_scraper0.py tests/integration/services/test_linkedin_accounts_scraper0.py tests/integration/services/test_runs_scraper0_gates.py tests/integration/jobs/test_discovery_scraper0.py tests/integration/jobs/test_watch_scraper0.py tests/integration/worker tests/integration/research tests/integration/web/test_scraper0_setup.py tests/integration/web/test_scraper0_advance_routes.py tests/integration/web/test_every_page_renders.py -q
uv run pytest tests/integration -q -n auto                 # the whole suite: every browser path unchanged
uv run pytest tests/e2e -q                                  # unchanged journeys still pass (live server, headless Chromium)
# production engine (hosted runs PostgreSQL): when a PG URL is available
SALES0_TEST_POSTGRES_URL="$SALES0_TEST_POSTGRES_URL" uv run pytest tests/integration/db/test_migration_q44_scraper0.py tests/integration/worker tests/integration/research/test_company_page_scraper0.py -q
```

Per-slice fast loops (a slice is done when its own line is green AND the unit + integration lines above are):
- A `uv run pytest tests/unit/test_scraper0_settings.py tests/unit/docs/test_env_docs.py tests/integration/db/test_migration_q44_scraper0.py tests/integration/services/test_linkedin_accounts_scraper0.py tests/integration/services/test_runs_scraper0_gates.py -q`
- B `uv run pytest tests/unit/scraper/test_scraper0_client.py tests/unit/scraper/test_scraper0_adapt.py tests/unit/scraper/test_scraper0_reactions.py -q`
- C `uv run pytest tests/unit/scraper/test_scraper0_searcher.py tests/integration/jobs -q`
- D `uv run pytest tests/integration/worker -q`
- E `uv run pytest tests/integration/research -q`
- F `uv run pytest tests/integration/web/test_scraper0_setup.py tests/integration/web/test_scraper0_advance_routes.py tests/integration/web/test_every_page_renders.py -q`
- G `uv run pytest tests/unit/test_cli_scraper0_check.py -q`

What the tests assert (computed values, not status codes alone): the success criteria of
[scraper0-backend](capabilities/scraper0-backend.md). In particular B's `test_scraper0_reactions.py` has one
parametrised case per row of the contract's `/v2` table and per row of its polled-job table, each with `usage` /
`partial` / `safety` absent and again null (and `data.result` null for `runner_offline` / `runner_busy` /
`runner_lost`); C's and D's run tests compare the stored `seen_posts` / enquiries / run and keyword counters of a
scraper0 run with the same fake posts read through the local and the hosted path (equal); D asserts each step's
measured duration (fake clock) stays under `SALES0_SCRAPER0_STEP_BUDGET_S` and that the only cancel ever recorded is the
Stop's; every suite asserts the sentinel API key appears in no captured log line or response body and that only the
three read actions were submitted.

**How the user tests it (handoff seed).** Local sales0 against your local scraper0 on `:5001`, your paired runner and
your real LinkedIn account. Reads only; each keyword pass is one LinkedIn page load.
1. **scraper0 side.** In the scraper0 dashboard (`http://127.0.0.1:5001`), **API keys** → create a key for the
   workspace. On your machine: `uv run scraper0 agent pair` (once), `uv run scraper0 agent login linkedin-com`, then
   keep `uv run scraper0 agent run` running.
2. **sales0 `.env`:** `SALES0_SCRAPER0_BASE_URL=http://127.0.0.1:5001`, `SALES0_SCRAPER0_API_KEY=s0k_…`. For a short
   first run also `SALES0_SCRAPE_MAX_KEYWORDS_PER_RUN=2`. Start `uv run python -m sales0` and sign in as an admin.
3. **CLI check (optional):** `uv run python -m sales0.cli scraper0-check --account 1` prints "Runner '<name>' online ·
   LinkedIn signed in · N / 2000 page loads today"; `… --keyword "hiring ai trainer"` reads one pass and prints counts
   only (posts, page loads 1, stop reason).
4. **Setup → LinkedIn accounts:** on your account set **Reads through** = *scraper0 runner*, leave the email (your
   sign-in email is the default) or type your scraper0 email, **Save**. Connect / Re-check disappear for that row.
   Press **Check scraper0**: the green line shows your runner online and signed in. Stop `scraper0 agent run` and press
   it again: "offline - start `scraper0 agent run`"; start it again.
5. **Run now** (Runs page). The step text says "through scraper0"; the scraper0 dashboard's jobs list shows one
   `search_posts` job per pass. The run ends "Run finished - scanned … · new … · relevant …", the Inbox / Skipped by AI
   tabs fill as with the browser, and a second run right after scans the same posts as "already seen".
6. **Prospect watch:** with a tracked person (a company's **Add person to track**), **Schedule → Profile watch → Run now**: a
   `recent_activity` job per profile; the watch log shows posts checked / new / relevant.
7. **Research:** on a prospect whose company has a LinkedIn page, press **Research**; the "LinkedIn page:" line says
   "being read through scraper0"; reload after a minute: "fetched <time>"; press **Research** again to use it.
8. **Switch back:** set **Reads through** = *This app's browser* and **Save**; the next run opens the sales0 Chrome as
   before (nothing was erased).
9. **Hosted (after deploy, same settings as Secret Manager + env):** switch the hosted default account to scraper0,
   **Run now**, and keep the Runs page open: it advances every 5 s ("This page keeps the run going while it is open").
   Close the tab mid-run and reopen it: the run continues from where it was. **Stop** during a pass: the scraper0 job
   shows `cancelled` and the run ends "Stopped by an admin." with the posts read so far kept.

Labelled limits (not stubs): a hosted scraper0 run advances only while a page is open or something calls
`POST /api/scraper0/tick` (configuring a scheduler for it is infra work, out of scope); the header status light still
describes the laptop worker. (Both since resolved: Cloud Scheduler calls the tick every minute, the light shows the runner,
and the laptop worker, its API and its settings are removed; see `capabilities/hosted-deployment.md`.)
