# sales0 as an MCP server (for Zer0)

sales0 exposes a small **read-only** [MCP](https://modelcontextprotocol.io) endpoint so the Zer0 master agent can answer
sales-pipeline questions in enough detail to act on (who, what stage, what next, with links into the app). Code: `src/sales0/web/routes/mcp.py` (transport/auth), `src/sales0/mcp/tools.py` (tools).

## Transport and auth

- `POST /mcp`: Streamable HTTP, stateless, JSON responses only (no SSE, no session id). JSON-RPC 2.0: `initialize`
  (echoes the client's `protocolVersion` if `2025-06-18` or `2025-03-26`, else answers `2025-06-18`),
  `notifications/initialized` (202, no body), `ping`, `tools/list`, `tools/call`. No batches. `GET /mcp` answers 405.
- `Authorization: Bearer <token>`, compared in constant time with `SALES0_MCP_TOKEN` (comma-separated to rotate).
  **Unset or empty = the endpoint is disabled and always answers 401**; it is never open. 401 carries a JSON-RPC error body.
- The route is exempt from the login/session middleware (like `/api/worker/*`) but never from the bearer check. The Host
  allow-list still applies (use the public host). Deploy: secret `sales0-mcp-token` (created by `deploy/deploy.sh --step secrets`,
  mounted as `SALES0_MCP_TOKEN`); give the same value to Zer0 as this agent's token.
- Tool failures (bad arguments, unknown tool) are `isError: true` results, not JSON-RPC errors. Results carry
  `structuredContent` plus the same JSON as a text item.

### Who is asking (`X-Zer0-Identity`)

Zer0 also sends `X-Zer0-Identity: <JWT>` naming the person. On `tools/call` sales0 verifies it (RS256 via Zer0's JWKS,
`iss`, `aud=sales0`, `exp`, `typ`, `tenant = SALES0_ZER0_TENANT`) and enforces the person's sales0 role: any tool needs
`viewer`+, `include_contact_details=true` needs `editor`+. A refusal is an `isError` result with a plain reason ("You
don't have access to sales0. Ask a Zer0 admin."). Without the header the call is legacy (as before, logged "no identity")
unless `SALES0_REQUIRE_IDENTITY=true`; with no `SALES0_ZER0_ISSUER` the header is ignored. The token is never logged.
Full rules: [zer0-identity.md](zer0-identity.md).

## Tools (all `annotations: {readOnlyHint: true}`)

| Tool | Arguments | Returns |
|---|---|---|
| `pipeline_summary` | none | prospects per stage, open leads per stage, won/lost/no-response in 90 days, active/legacy clients, follow-ups due/overdue (`crm.pipeline.summary`) |
| `list_pipeline` | `kind` (prospects/leads), `stage`, `q`, `priority`, `owner`, `source`, `date_from`, `date_to`, `limit` | board columns with `total` and up to `limit` cards (`crm.pipeline.board`) |
| `due_follow_ups` | `owner`, `due_from`, `due_to`, `limit` | overdue and due-today follow-ups: who, company, kind, due date, planned channel, assignee, contact name, review status, waiting e-mail draft (id + state), note (`crm.followups.list_due`) |
| `search_companies` | `q`, `stage`, `priority`, `owner`, `date_from`, `date_to`, `limit` | companies with stage, status, priority, offerings and counts (`crm.companies.list_companies`) |
| `company_details` | `company_id` or `name`, `include_contact_details`, `limit` | one company: stage, status, owner, priority, tags, notes, people (name, title, role), open lead, last touch, next + open follow-ups, stage history, recent activity, e-mail metadata, enquiries (`crm.companies.get_company`, `crm.lifecycle.life_view` / `person_roles`, `crm.followups.for_prospect` / `for_lead`) |
| `outreach_status` | `owner`, `date_from`, `date_to`, `include_contact_details`, `limit` | counts and newest-first lists of e-mails `waiting` (draft / edited / approved), `sent`, `replied`, `failed` (`outreach.overview.status_overview`) |

Every tool reuses the existing CRM / outreach service queries; nothing writes, sends, or calls a paid API.

### Filters (only real columns)

| Argument | Meaning |
|---|---|
| `owner` | a team member's name (case-insensitive; a unique part of it is enough) or id. `list_pipeline` / `search_companies`: the company owner (`companies.owner_member_id`). `due_follow_ups`: the assignee, plus follow-ups assigned to nobody (the Inbox rule, `follow_ups.assignee_member_id`). `outreach_status`: the sender (`outreach_messages.member_id`). An unknown or ambiguous name is an error that lists the team. |
| `priority` | `high` / `medium` / `low` / `none`: the prospect's priority (`prospects.priority`); for a company, its primary prospect's. |
| `source` | `list_pipeline` only: `enquiry` / `sheet` / `manual` / `import` (`prospects.source`). Companies and follow-ups have no source column, so no filter. |
| `stage` | `list_pipeline`: a prospect or lead stage. `search_companies`: `prospect` / `lead` / `client` (`companies.stage`). |
| `date_from`, `date_to` | inclusive days (`YYYY-MM-DD`) in the app's time zone. `list_pipeline`: prospect added (`prospects.created_at`) or lead opened (`leads.opened_at`). `search_companies`: company added (`companies.created_at`). `outreach_status`: draft created for `waiting`, `sent_at` for `sent`, `last_reply_at` for `replied`, last change for `failed`. |
| `due_from`, `due_to` | `due_follow_ups`: the due date. Only follow-ups already due (today or earlier) are listed, so a future day returns nothing. |

### Bounds

`limit` defaults to 20, max 50 (rows per list; in `company_details` it bounds `recent_activity`). Inside `company_details`:
at most 25 people, 10 open follow-ups, 10 e-mails, 10 enquiries, 20 stage-history rows. List text (follow-up notes,
subjects, enquiry summaries) is clipped to 200 characters; company notes and activity text in `company_details` to 500.
Every list comes with its true total (`total`, `people_total`, `open_follow_ups_total`, ...).

### Links into the app

Every company, prospect / lead card, person, follow-up, e-mail and enquiry carries an absolute `url`, and each result has
the `url` of the matching list page. They are built from `SALES0_PUBLIC_BASE_URL` and the real routes:
`/companies/{id}` (also the target for prospect and lead cards and follow-ups, since the company page is where they
live), `/contacts/{id}`, `/outreach/messages/{id}`, `/enquiries/{id}`, `/pipeline`, `/pipeline?tab=prospects|leads`,
`/companies`, `/outreach`. An e-mail row also has `company_url`. **With no `SALES0_PUBLIC_BASE_URL` the `url` fields are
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
- **Same answer for every asker (above the role gate).** No tool declares `audience`, `conversation` or `asker_slack_id`,
  so Zer0 injects nothing (stray values are dropped). Anyone with a sales0 role sees the whole team's pipeline and e-mail
  metadata, like an admin; contact details need `editor` when the call carries an identity.

## Try it

```bash
export SALES0_MCP_TOKEN=$(openssl rand -base64 36)   # then start sales0
curl -s -X POST http://127.0.0.1:8765/mcp -H "Authorization: Bearer $SALES0_MCP_TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Tests: `tests/integration/web/test_mcp.py`, `tests/integration/web/test_zer0_mcp.py` (identity, fake Zer0 issuer).
