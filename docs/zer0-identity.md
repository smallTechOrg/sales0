# Zer0 identity in sales0 (contract v1, agent side)

Zer0 is the identity hub: one Google sign-in for every smallTech agent. It keeps tenants, members and per-agent roles
and signs RS256 tokens. sales0 verifies those tokens and makes its own access decisions. This page covers what sales0
does; the contract itself lives with Zer0 (identity contract v1).

Code: `src/sales0/integrations/zer0.py` (verification, JWKS cache, code exchange), `src/sales0/web/routes/mcp.py`
(MCP identity), `src/sales0/web/routes/zer0_auth.py` (web sign-in), `src/sales0/services/team/zer0_login.py` (person ->
team member), `src/sales0/web/auth.py` (viewer = read-only). Tests: `tests/unit/test_zer0_verify.py`,
`tests/integration/web/test_zer0_mcp.py`, `tests/integration/web/test_zer0_login.py` (fake issuer:
`tests/support/fake_zer0.py`).

## Settings

| Variable | Kind | Meaning |
|---|---|---|
| `SALES0_ZER0_ISSUER` | env | Zer0's public base URL = `iss`. Discovery at `{iss}/.well-known/openid-configuration`, keys from its `jwks_uri`. |
| `SALES0_ZER0_TENANT` | env | the tenant this deployment serves (`smalltech`). Tokens for another tenant are refused. |
| `SALES0_ZER0_CLIENT_ID` | env | OIDC client id at Zer0 (`sales0`). |
| `SALES0_ZER0_CLIENT_SECRET` | secret (`sales0-zer0-client-secret`) | OIDC client secret. |
| `SALES0_REQUIRE_IDENTITY` | env, default `false` | MCP: refuse a `tools/call` without a valid `X-Zer0-Identity`. Needs issuer + tenant (boot refuses otherwise). |
| `SALES0_LEGACY_LOGIN` | env, default `false` | keep the email + password form next to Zer0 sign-in (break-glass). |

- Issuer + tenant: `X-Zer0-Identity` on `POST /mcp` is verified and enforced.
- Issuer + tenant + client id + client secret: "Sign in with Google" via Zer0 is the web login.
- Issuer unset: nothing changes (today's login; `/mcp` ignores the header and logs `mcp_identity_not_configured`).

Verification (both parts): RS256 only, `kid` from the cached JWKS (at most 1 h; one refetch on an unknown `kid`, at most
one such refetch per 30 s), `iss` exact (a trailing `/` is ignored), `aud`, `exp` / `iat` / `nbf` with 60 s skew,
lifetime (`exp - iat`) at most 300 s for identity tokens and 600 s for ID tokens, `typ = "zer0-identity"` for identity
tokens, `nonce` for ID tokens, `tenant` = `SALES0_ZER0_TENANT`. Tokens are never logged; logs carry `sub`, `tenant`,
the tool and the decision.

## A. MCP (`POST /mcp`)

The bearer token (`SALES0_MCP_TOKEN`) is still required for every request. On `tools/call`:

| Situation | Result |
|---|---|
| no header, `SALES0_REQUIRE_IDENTITY=false` | runs as before (legacy), logged `decision=allowed_no_identity identity="no identity"` |
| no header, `SALES0_REQUIRE_IDENTITY=true` | refused |
| header present (either setting) | verified; invalid (signature, iss, aud, expired, typ, unknown kid) = refused |
| other tenant | refused: "You don't have access to sales0 for this organisation. Ask a Zer0 admin." |
| no sales0 role | refused: "You don't have access to sales0. Ask a Zer0 admin." |
| viewer+ | every tool (all are reads) |
| `include_contact_details=true` | needs editor+; a viewer gets a plain reason to ask again without it or ask for editor |

A refusal is a tool result with `isError: true` and the reason as text, never a JSON-RPC error. `initialize`,
`tools/list` and `ping` do not look at the header (`tools/list` stays unfiltered; Zer0 filters what it offers).

## B. Web sign-in

1. `/login` shows only **Sign in with Google** (plus the password form when `SALES0_LEGACY_LOGIN=true`).
   `POST /login` answers 403 otherwise, and password sessions from before the switch stop working.
2. `GET /auth/zer0/start?next=...` creates `state`, `nonce` and a PKCE verifier, keeps them for 10 minutes in an
   encrypted, HttpOnly, SameSite=Lax cookie bound to this browser, and redirects to Zer0's `authorization_endpoint` with
   `response_type=code`, `client_id`, `redirect_uri`, `scope=openid email profile`, `state`, `nonce`,
   `code_challenge` (S256) and `tenant`.
3. `GET /auth/zer0/callback` checks `state`, posts the code to the `token_endpoint` (client_secret_basic,
   `code_verifier`, the same `redirect_uri`), verifies the ID token (above, plus `nonce`), maps the person to a team
   member and starts sales0's own session (`sales0_session`, `SALES0_SESSION_DAYS`). Logout ends only that session.

**Redirect URI.** Built from the host the browser is on, which the Host allow-list has already accepted
(`SALES0_ALLOWED_HOSTS`, the host of `SALES0_PUBLIC_BASE_URL`, loopback): `https://<host>/auth/zer0/callback` for a public
name, the request's own scheme on loopback. Register exactly:

- `https://sales0.smalltech.in/auth/zer0/callback` (the address the team uses)
- `https://sales0-870371939888.us-central1.run.app/auth/zer0/callback` only if people also sign in on the run.app URL
- `http://127.0.0.1:8765/auth/zer0/callback` for local testing against a real Zer0, if wanted

**Who you are in sales0.** Team members are sales0's users; the per-person Gmail connection, owned companies, assigned
follow-ups and sent e-mails all hang off the member. A Zer0 sign-in resolves to: the member already linked to this Zer0
user (`team_members.zer0_tenant` + `zer0_sub`), else the member with the same e-mail address (case-insensitive; that
member is then linked, so an existing person keeps their Gmail connection and history), else a new member created on
first sign-in (name from Zer0). An e-mail Zer0 marks `email_verified: false` is refused; an e-mail already linked to a different Zer0 user is
refused (409); a member deactivated in sales0 stays out.

**Roles.** Zer0 `admin` = sales0 admin (Users page, AI settings, act-as); `editor` and `viewer` = sales0 member. The
sales0 role follows Zer0 at every sign-in, except that the last active admin is never demoted. A `viewer` session is
read-only: pages render (with a "View only" banner) but every POST/PUT/PATCH/DELETE to the app answers 403
`read_only` ("You have view-only access ..."); logging out still works. Incidental writes a page view makes (caches,
read markers) still happen.

## Rollout

1. Zer0 registers client `sales0` with the redirect URI above and gives sales0 people roles.
2. `SALES0_ZER0_CLIENT_SECRET=<value> bash deploy/deploy.sh --apply --step secrets` (creates `sales0-zer0-client-secret`).
3. Set `ZER0_ISSUER` in `deploy/deploy.sh` (default empty = off) and deploy. MCP then verifies the header whenever Zer0
   sends it; web login is Google via Zer0.
4. When Zer0 always sends `X-Zer0-Identity`, set `REQUIRE_IDENTITY=true` in `deploy/deploy.sh`.
5. Break-glass: `LEGACY_LOGIN=true` brings the password form back (the admin password is still in `sales0-app-password`).
