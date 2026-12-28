# sales0 as an MCP server (for Zer0)

sales0 exposes a small [MCP](https://modelcontextprotocol.io) endpoint so the Zer0 master agent can answer
sales-pipeline questions in enough detail to act on (who, what stage, what next, with links into the app) and, after the
person confirms in Slack, make a few small changes (SMA-105). Code: `src/sales0/web/routes/mcp.py` (transport/auth),
`src/sales0/mcp/tools.py` (read tools), `src/sales0/mcp/write_tools.py` (write tools).

## Transport and auth

- `POST /mcp`: Streamable HTTP, stateless, JSON responses only (no SSE, no session id). JSON-RPC 2.0: `initialize`
  (echoes the client's `protocolVersion` if `2025-06-18` or `2025-03-26`, else answers `2025-06-18`),
  `notifications/initialized` (202, no body), `ping`, `tools/list`, `tools/call`. No batches. `GET /mcp` answers 405.
- `Authorization: Bearer <token>`, compared in constant time with `SALES0_MCP_TOKEN` (comma-separated to rotate).
  **Unset or empty = the endpoint is disabled and always answers 401**; it is never open. 401 carries a JSON-RPC error body.
- The route is exempt from the login/session middleware (like `/api/data/*`) but never from the bearer check. The Host
  allow-list still applies (use the public host). Deploy: secret `sales0-mcp-token` (created by `deploy/deploy.sh --step secrets`,
  mounted as `SALES0_MCP_TOKEN`); give the same value to Zer0 as this agent's token.
- Tool failures (bad arguments, unknown tool) are `isError: true` results, not JSON-RPC errors. Results carry
  `structuredContent` plus the same JSON as a text item.

### Who is asking (`X-Zer0-Identity`)

Zer0 also sends `X-Zer0-Identity: <JWT>` naming the person. On `tools/call` sales0 verifies it (RS256 via Zer0's JWKS,
`iss`, `aud=sales0`, `exp`, `typ`, `tenant = SALES0_ZER0_TENANT`) and enforces the person's sales0 role: any tool needs
`viewer`+, `include_contact_details=true` and every write tool need `editor`+. A refusal is an `isError` result with a plain reason ("You
don't have access to sales0. Ask a Zer0 admin."). A `tools/call` without the header, or while
`SALES0_ZER0_ISSUER` / `SALES0_ZER0_TENANT` are unset, is refused the same way. The token is never logged.
Full rules: [zer0-identity.md](zer0-identity.md).

## Read tools (all `annotations: {readOnlyHint: true}`)

| Tool | Arguments | Returns |
|---|---|---|
| `pipeline_summary` | none | prospects per stage, open leads per stage, won/lost/no-response in 90 days, active/legacy clients, follow-ups due/overdue (`crm.pipeline.summary`) |
| `list_pipeline` | `kind` (prospects/leads), `stage`, `q`, `priority`, `owner`, `source`, `from`, `to`, `limit` | board columns, each with `total`, `shown`, `truncated` and up to `limit` cards; overall `total` / `truncated` (`crm.pipeline.board`) |
| `due_follow_ups` | `owner`, `from`, `to`, `limit` | overdue and due-today follow-ups: who, company, kind, due date, planned channel, assignee, contact name, review status, waiting e-mail draft (id + state), note (`crm.followups.list_due`) |
| `search_companies` | `q`, `stage`, `priority`, `owner`, `from`, `to`, `limit` | companies with stage, status, priority, offerings and counts (`crm.companies.list_companies`) |
| `company_details` | `company_id` or `name`, `include_contact_details`, `limit` | one company: stage, status, owner, priority, tags, notes, people (name, title, role), open lead, last touch, next + open follow-ups, stage history, recent activity, e-mail metadata, enquiries (`crm.companies.get_company`, `crm.lifecycle.life_view` / `person_roles`, `crm.followups.for_prospect` / `for_lead`) |
| `outreach_status` | `owner`, `from`, `to`, `include_contact_details`, `limit` | counts and newest-first lists of e-mails `waiting` (draft / edited / approved), `sent`, `replied`, `failed` (`outreach.overview.status_overview`) |

Every read tool reuses the existing CRM / outreach service queries; nothing writes, sends, or calls a paid API.

## Write tools (SMA-105)

Write tools carry **no `readOnlyHint`** (annotations `{destructiveHint: false}`), so Zer0 shows the person a
Confirm / Cancel card in Slack and calls the tool only after Confirm. Each one calls the same service the web form calls,
so validation, timeline entries and side effects match a click in the app.

| Tool | Arguments | What it does (service) |
|---|---|---|
| `move_company_stage` | `company_id` or `name`, `stage` (`prospect:<stage>`, `lead:<stage>`, `client`, `closed:<off-ramp>`), `reason` | moves the company like a board drag (`crm.lifecycle.move_to`) |
| `add_note` | `company_id` / `name` (company note) or `contact_id` (person note), `text` | a timeline note (`crm.timeline.add_note`) |
| `log_touch` | `company_id` / `name` and/or `contact_id`, `how` (email/call/whatsapp/linkedin/meeting/other), `text`, `happened_on` | an entry in the company's follow-up log, no AI (`crm.followup_log.add_note`); a first touch records the contact date and schedules the usual follow-ups, as in the app |
| `save_person` | `company_id` / `name`, `full_name`, `email`, `phone`, `title`, `linkedin_url`, `role`; `contact_id` to update someone | adds a person to the company like the Add person form (`crm.lifecycle.add_person`; an email already on file matches that person), or updates the given person and links them to the company (SMA-277) |
| `create_follow_up` | `company_id` / `name`, `due_on`, `note`, `channel`, `assignee` (name; default the asker), `contact_id` | a follow-up on the open lead, else the primary prospect (`crm.followups.add_custom`) |
| `snooze_follow_up` | `follow_up_id`, `due_on` | new due date (`crm.followups.snooze`) |
| `complete_follow_up` | `follow_up_id`, `channel`, `note` | marks it done (`crm.followups.complete`) |
| `draft_outreach_email` | `follow_up_id`, or `company_id` / `name` | one AI call writes a **draft** in the asker's outbox: for a follow-up (`followup_drafts`, same eligibility rules), else the company's next open e-mail follow-up, else its first e-mail (`outreach.drafting.generate_draft`, like Compose). **Never approves or sends**; the result has the draft's id, state and link, never its text |

Every write tool also declares `asker_slack_id` (Zer0 fills it in) for the audit trail.

- **Who.** The route needs the Zer0 role `editor`+ (a viewer gets an `isError` result: "Changing sales0 data needs the
  editor role ...") and maps the identity to the person's sales0 team member exactly like the web sign-in (linked
  `zer0_sub`, else the same verified e-mail; `team.zer0_login.existing_member_for_identity`), but read-only: a person
  with no team member (never signed in, not added on the Users page) or a deactivated one is refused; nothing is
  created. The change is made in that member's name (timeline actor, follow-up creator / default assignee, draft owner).
- **Result.** `changed` (false = it was already so, nothing done), `summary` (one sentence), the record ids, and `url`
  (the company page, person page or `/outreach/messages/{id}` for a draft; plus `company_url`) when
  `SALES0_PUBLIC_URL` is set.
- **Idempotent where cheap.** Moving a company to the stage it is at, completing a done follow-up, snoozing to the same
  date, a draft request when the asker already has one waiting, and the same note / touch / follow-up by the same person
  within 10 minutes all return `changed: false`.
- **Errors** (`isError: true`, plain text): unknown ids ("No company with company_id 42. Use search_companies ..."), bad
  values, and the service's own refusals (a follow-up in review, a company that cannot go back to Prospects, Do not
  contact, unsubscribed recipient, the thread belongs to another member, AI unavailable, spend cap). A refused or failed
  write changes nothing (one transaction).
- **Audit.** One `mcp_write` log line per write call: `tool`, `sub`, `tenant`, `role`, `slack_user`, `member_id`,
  `decision` (`done` / `rejected` / `refused_<reason>`), `changed` and the record ids (`company_id`, `contact_id`,
  `follow_up_id`, `message_id`, `note_id`, `touch_id`, `prospect_id`). Never tokens, never note or e-mail text.

### Filters (only real columns)

| Argument | Meaning |
|---|---|
| `owner` | a team member's name (case-insensitive; a unique part of it is enough) or id. `list_pipeline` / `search_companies`: the company owner (`companies.owner_member_id`). `due_follow_ups`: the assignee, plus follow-ups assigned to nobody (the Inbox rule, `follow_ups.assignee_member_id`). `outreach_status`: the sender (`outreach_messages.member_id`). An unknown or ambiguous name is an error that lists the team. |
| `priority` | `high` / `medium` / `low` / `none`: the prospect's priority (`prospects.priority`); for a company, its primary prospect's. |
| `source` | `list_pipeline` only: `enquiry` / `sheet` / `manual` / `import` (`prospects.source`). Companies and follow-ups have no source column, so no filter. |
| `stage` | `list_pipeline`: a prospect or lead stage. `search_companies`: `prospect` / `lead` / `client` (`companies.stage`). |
| `from`, `to` | agent standard (SMA-121): an ISO 8601 date (`YYYY-MM-DD`, midnight in the app's time zone) or date-time (no offset = the app's time zone); `from` inclusive, **`to` exclusive** (for "up to and including 31 Jan" pass `2026-02-01`); `from` must be before `to`. `list_pipeline`: prospect added (`prospects.created_at`) or lead opened (`leads.opened_at`). `search_companies`: company added (`companies.created_at`). `outreach_status`: draft created for `waiting`, `sent_at` for `sent`, `last_reply_at` for `replied`, last change for `failed`. |
`due_follow_ups`: the due date (a follow-up is due for a whole day; it is kept when that day overlaps `[from, to)`). Only follow-ups already due (today or earlier) are listed, so a future day returns nothing. The old names `date_from` / `date_to` / `due_from` / `due_to` are refused with an error naming the new ones (never silently ignored). |

### Bounds

`limit` defaults to 20, max 50 (rows per list; in `company_details` it bounds `recent_activity`). Inside `company_details`:
at most 25 people, 10 open follow-ups, 10 e-mails, 10 enquiries, 20 stage-history rows. List text (follow-up notes,
subjects, enquiry summaries) is clipped to 200 characters; company notes and activity text in `company_details` to 500.
Every list comes with its true total (`total`, `people_total`, `open_follow_ups_total`, ...). The list tools also say
`truncated: true` when more matched than were returned: `search_companies` and `due_follow_ups` at the top level,
`list_pipeline` per column and overall (`total` = the sum of the shown columns), `outreach_status` per bucket and overall
(the buckets overlap, so there is no grand total).

### Links into the app

Every company, prospect / lead card, person, follow-up, e-mail and enquiry carries an absolute `url`, and each result has
the `url` of the matching list page. They are built from `SALES0_PUBLIC_URL` and the real routes:
`/companies/{id}` (also the target for prospect and lead cards and follow-ups, since the company page is where they
live), `/contacts/{id}`, `/outreach/messages/{id}`, `/enquiries/{id}`, `/pipeline`, `/pipeline?tab=prospects|leads`,
`/companies`, `/outreach`. An e-mail row also has `company_url`. **With no `SALES0_PUBLIC_URL` the `url` fields are
omitted** (never a relative or guessed link); a record with no page (a prospect without a company) has none either. The
links open behind the normal login: a non-admin following a link to someone else's e-mail gets the app's usual 404.

## Privacy decisions

sales0 sends from each person's own Gmail, so the endpoint **never** returns e-mail / message bodies, reply text or
snippets, drafts' text, OAuth data, tokens, team members' e-mail addresses, or LinkedIn post text.

- **Contact details are opt-in.** `company_details` and `outreach_status` take `include_contact_details` (boolean,
  default `false`; the schema and the tool description say it returns personal data). Only with `true` do they return
  people's e-mail addresses, phone numbers and personal LinkedIn links (`company_details`) or the recipient addresses
  of an e-mail (`outreach_status`). The other tools never return them. Results say `contact_details_included`.
- **Names, titles and roles are returned by default**: they are what makes an answer usable ("talk to Dev, the HR head").
- **Free text is masked.** Company notes, activity text, follow-up notes and lead outcome notes have e-mail addresses
  and phone-like numbers (10+ digits) replaced by `[email hidden]` / `[phone hidden]` unless `include_contact_details`
  is true. This is a pattern match on text the team typed, so treat it as best effort, not a guarantee.
- **Notes are now exposed** (clipped): company notes and timeline notes in `company_details`. They are team-written
  CRM text that every logged-in team member already sees on the company page.
- **Outreach is metadata only**: subject (the Outbox and the company page already show it in lists), state, sender
  name, company, dates, reply status. A "reply received" activity row carries no text at all, because its note can
  quote the reply.
- **Same answer for every asker (above the role gate).** No read tool declares `audience`, `conversation` or
  `asker_slack_id`, so Zer0 injects nothing into them (stray values are dropped). Anyone with a sales0 role sees the whole team's pipeline and e-mail
  metadata, like an admin; contact details need `editor` when the call carries an identity.

## Try it

```bash
export SALES0_MCP_TOKEN=$(openssl rand -base64 36)   # then start sales0
curl -s -X POST http://127.0.0.1:8765/mcp -H "Authorization: Bearer $SALES0_MCP_TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Tests: `tests/integration/web/test_mcp.py`, `tests/integration/web/test_zer0_mcp.py` (identity, fake Zer0 issuer),
`tests/integration/web/test_mcp_writes.py` (write tools).
