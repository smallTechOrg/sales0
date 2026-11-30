# sales0 as an MCP server (for Zer0)

sales0 exposes a small **read-only** [MCP](https://modelcontextprotocol.io) endpoint so the Zer0 master agent can answer
sales-pipeline questions. Code: `src/sales0/web/routes/mcp.py` (transport/auth), `src/sales0/mcp/tools.py` (tools).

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

## Tools (all `annotations: {readOnlyHint: true}`)

| Tool | Arguments | Returns |
|---|---|---|
| `pipeline_summary` | none | prospects per stage, open leads per stage, won/lost/no-response in 90 days, active/legacy clients, follow-ups due/overdue (`crm.pipeline.summary`) |
| `list_pipeline` | `kind` (prospects/leads), `stage`, `q`, `limit` | board columns with `total` and up to `limit` cards (`crm.pipeline.board`) |
| `due_follow_ups` | `limit` | overdue and due-today follow-ups: who, kind, due date, planned channel, note clipped to 200 chars (`crm.followups.list_due`) |
| `search_companies` | `q`, `limit` | companies with stage, priority and counts (`crm.companies.list_companies`) |

`limit` defaults to 20, max 50. Every tool reuses the existing CRM service queries; nothing writes, sends, or calls a paid API.

## Privacy decisions

sales0 sends from each person's own Gmail, so the endpoint exposes **no email/message bodies, drafts, OAuth data, tokens,
contact e-mail addresses or phone numbers, LinkedIn post text, or company notes**. Only CRM/pipeline counts and bounded lists
of business names, stages, priorities and dates. No tool declares `audience`, `conversation` or `asker_slack_id`, so Zer0
injects nothing and answers are identical for every asker (stray values are dropped).

## Try it

```bash
export SALES0_MCP_TOKEN=$(openssl rand -base64 36)   # then start sales0
curl -s -X POST http://127.0.0.1:8765/mcp -H "Authorization: Bearer $SALES0_MCP_TOKEN" -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

Tests: `tests/integration/web/test_mcp.py`.
