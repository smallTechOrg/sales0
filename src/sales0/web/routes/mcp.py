"""``POST /mcp`` - read-only MCP server (Streamable HTTP, stateless, JSON responses only) for the Zer0 master agent.

Not behind the login (the session middleware lists ``/mcp`` as open) but EVERY request is authenticated here with
``Authorization: Bearer <token>`` against ``SALES0_MCP_TOKEN`` (comma-separated allowed; constant-time compare).
With no token configured the endpoint is disabled: it answers 401, it is never open. See docs/mcp.md.

Zer0 identity (contract A, docs/zer0-identity.md): a ``tools/call`` may carry ``X-Zer0-Identity`` (a JWT naming the
person asking). With one, it is always verified and the person's sales0 role enforced (viewer+ for every tool, editor+
for ``include_contact_details=true``). Without one the call is legacy (logged "no identity") unless
``SALES0_REQUIRE_IDENTITY=true``. Refusals are ``isError`` tool results with a plain reason. The token is never logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from sales0 import __version__
from sales0.config import Settings, get_settings
from sales0.db.engine import session_scope
from sales0.integrations import zer0
from sales0.logging import get_logger
from sales0.mcp.tools import BY_NAME, TOOLS, ToolError

router = APIRouter()
log = get_logger("sales0.mcp")

SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26")
_HEADERS = {"Cache-Control": "no-store"}


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def authorized(header: str, tokens: list[str]) -> bool:
    scheme, _, supplied = header.partition(" ")
    if scheme.lower() != "bearer" or not supplied.strip():
        return False
    given = _digest(supplied.strip())
    ok = False
    for t in tokens:  # no early exit: constant work per configured token
        ok |= hmac.compare_digest(given, _digest(t))
    return ok


def _rpc_error(id_: Any, code: int, message: str, status: int = 200, headers: dict[str, str] | None = None) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "error": {"code": code, "message": message}}, status_code=status,
                        headers={**_HEADERS, **(headers or {})})


def _result(id_: Any, result: dict[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": id_, "result": result}, headers=_HEADERS)


def _tool_result(payload: dict[str, Any], *, is_error: bool = False) -> dict[str, Any]:
    text = json.dumps(payload, ensure_ascii=False, default=str)
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}], "isError": is_error}
    if not is_error:
        out["structuredContent"] = json.loads(text)
    return out


IDENTITY_HEADER = "x-zer0-identity"
NO_ACCESS = "You don't have access to sales0. Ask a Zer0 admin."
NEEDS_IDENTITY = "sales0 needs to know who is asking: this call carried no Zer0 identity. Ask a Zer0 admin."
NOT_VERIFIED = "Your Zer0 identity could not be verified ({reason}), so sales0 refused the call. Try again; if it keeps failing, ask a Zer0 admin."
WRONG_TENANT = "You don't have access to sales0 for this organisation. Ask a Zer0 admin."
NEEDS_EDITOR = ("Contact details (e-mail addresses, phone numbers, personal LinkedIn links) need the editor role in sales0, and "
                "you are a viewer. Ask again without include_contact_details, or ask a Zer0 admin for editor access.")
UNAVAILABLE = "sales0 could not check your Zer0 identity right now (Zer0 unreachable). Try again shortly."


class Refusal(Exception):
    def __init__(self, message: str, decision: str) -> None:
        super().__init__(message)
        self.message = message
        self.decision = decision


def _identity(header: str | None, settings: Settings) -> zer0.Identity | None:
    """The verified caller, None for a legacy call, or Refusal. Never logs the token."""
    if header is None or not header.strip():
        if settings.require_identity:
            raise Refusal(NEEDS_IDENTITY, "refused_no_identity")
        return None
    if not settings.zer0_identity_enabled:
        # Identity cannot be verified without SALES0_ZER0_ISSUER/TENANT: the rollout switch is off, the call is legacy.
        log.warning("mcp_identity_not_configured")
        return None
    try:
        return zer0.verify_identity_header(header.strip(), settings)
    except zer0.Zer0Error as exc:
        if exc.reason == "tenant":
            raise Refusal(WRONG_TENANT, "refused_tenant") from None
        if exc.reason == "unavailable":
            raise Refusal(UNAVAILABLE, "refused_unavailable") from None
        raise Refusal(NOT_VERIFIED.format(reason=exc.message.rstrip(".").lower()), f"refused_invalid_{exc.reason}") from None


def _authorize(identity: zer0.Identity | None, args: dict[str, Any]) -> None:
    if identity is None:
        return  # legacy: the bearer token alone, as before
    if not identity.at_least("viewer"):
        raise Refusal(NO_ACCESS, "refused_no_role")
    if args.get("include_contact_details") is True and not identity.at_least("editor"):
        raise Refusal(NEEDS_EDITOR, "refused_contact_details")


def _call_tool(params: dict[str, Any], identity_header: str | None = None, settings: Settings | None = None) -> dict[str, Any]:
    settings = settings or get_settings()
    name = params.get("name")
    tool = BY_NAME.get(name) if isinstance(name, str) else None
    if tool is None:
        return _tool_result({"error": f"Unknown tool: {name!r}"}, is_error=True)
    args = params.get("arguments") or {}
    if not isinstance(args, dict):
        return _tool_result({"error": "arguments must be an object"}, is_error=True)
    allowed = set(tool.input_schema.get("properties", {}))
    # Zer0 may inject audience/conversation/asker_slack_id only into tools that declare them; ignore stray ones.
    args = {k: v for k, v in args.items() if k in allowed}
    identity: zer0.Identity | None = None
    try:
        identity = _identity(identity_header, settings)
        _authorize(identity, args)
    except Refusal as refused:
        log.warning("mcp_tool_call", tool=tool.name, decision=refused.decision,
                    sub=identity.sub if identity else None, tenant=identity.tenant if identity else None)
        return _tool_result({"error": refused.message}, is_error=True)
    if identity is None:
        log.info("mcp_tool_call", tool=tool.name, decision="allowed_no_identity", identity="no identity")
    else:
        log.info("mcp_tool_call", tool=tool.name, decision="allowed", sub=identity.sub, tenant=identity.tenant,
                 role=identity.role)
    try:
        with session_scope() as db:
            return _tool_result(tool.run(db, args))
    except ToolError as exc:
        return _tool_result({"error": str(exc)}, is_error=True)
    except Exception:  # noqa: BLE001 - a tool failure is a tool error, never a transport error
        log.exception("mcp_tool_failed", tool=tool.name)
        return _tool_result({"error": "The tool failed unexpectedly."}, is_error=True)


@router.get("/mcp")
def mcp_get() -> Response:
    return Response(status_code=405, headers={"Allow": "POST", **_HEADERS})


@router.post("/mcp")
async def mcp_post(request: Request) -> Response:
    tokens = get_settings().mcp_tokens
    if not tokens or not authorized(request.headers.get("authorization", ""), tokens):
        if tokens:
            log.warning("mcp_auth_rejected", client=request.client.host if request.client else "unknown")
        return _rpc_error(None, -32001, "Unauthorized: a valid bearer token is required.", 401, {"WWW-Authenticate": "Bearer"})
    try:
        msg = json.loads(await request.body())
    except ValueError:
        return _rpc_error(None, -32700, "Parse error", 400)
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or not isinstance(msg.get("method"), str):
        return _rpc_error(None, -32600, "Invalid request (batches are not supported)", 400)
    method, id_ = msg["method"], msg.get("id")
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
    if "id" not in msg:  # a notification (notifications/initialized, ...): accepted, no body
        return Response(status_code=202, headers=_HEADERS)
    if method == "initialize":
        asked = params.get("protocolVersion")
        return _result(id_, {
            "protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "sales0", "version": __version__},
        })
    if method == "ping":
        return _result(id_, {})
    if method == "tools/list":
        return _result(id_, {"tools": [
            {"name": t.name, "description": t.description, "inputSchema": t.input_schema, "annotations": {"readOnlyHint": True}}
            for t in TOOLS
        ]})
    if method == "tools/call":
        header = request.headers.get(IDENTITY_HEADER)
        return _result(id_, await run_in_threadpool(_call_tool, params, header))
    return _rpc_error(id_, -32601, f"Method not found: {method}")
