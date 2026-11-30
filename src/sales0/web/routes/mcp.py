"""``POST /mcp`` - read-only MCP server (Streamable HTTP, stateless, JSON responses only) for the Zer0 master agent.

Not behind the login (the session middleware lists ``/mcp`` as open) but EVERY request is authenticated here with
``Authorization: Bearer <token>`` against ``SALES0_MCP_TOKEN`` (comma-separated allowed; constant-time compare).
With no token configured the endpoint is disabled: it answers 401, it is never open. See docs/mcp.md.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response

from sales0 import __version__
from sales0.config import get_settings
from sales0.db.engine import session_scope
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


def _call_tool(params: dict[str, Any]) -> dict[str, Any]:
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
        return _result(id_, _call_tool(params))
    return _rpc_error(id_, -32601, f"Method not found: {method}")
