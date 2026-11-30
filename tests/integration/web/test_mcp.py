"""POST /mcp: bearer auth (disabled when unset), the JSON-RPC handshake, and the read-only tools."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from sales0.config import reset_settings
from sales0.db.engine import session_scope
from sales0.services.crm import companies

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def rpc(client: TestClient, method: str, params: dict[str, Any] | None = None, *, id_: int | None = 1, headers=AUTH):  # noqa: ANN001
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if id_ is not None:
        body["id"] = id_
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=headers)


@pytest.fixture
def mcp(monkeypatch: pytest.MonkeyPatch, db_url: str):  # noqa: ANN001, ARG001
    monkeypatch.setenv("SALES0_MCP_TOKEN", f"old-{'o' * 36},{TOKEN}")
    reset_settings()
    from sales0.web.app import create_app

    with TestClient(create_app()) as c:
        yield c


def test_disabled_when_token_unset(client: TestClient) -> None:
    for headers in ({}, AUTH):
        r = rpc(client, "ping", headers=headers)
        assert r.status_code == 401
        assert r.json()["error"]["code"] == -32001
        assert r.headers["www-authenticate"] == "Bearer"


def test_missing_wrong_and_malformed_bearer_rejected(mcp: TestClient) -> None:
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": TOKEN}, {"Authorization": "Basic " + TOKEN}):
        r = rpc(mcp, "ping", headers=headers)
        assert r.status_code == 401
        assert r.json()["jsonrpc"] == "2.0" and "error" in r.json()


def test_either_comma_separated_token_works_and_get_is_405(mcp: TestClient) -> None:
    assert rpc(mcp, "ping", headers={"Authorization": f"Bearer old-{'o' * 36}"}).json()["result"] == {}
    assert mcp.get("/mcp", headers=AUTH).status_code == 405


def test_initialize_negotiates_version(mcp: TestClient) -> None:
    r = rpc(mcp, "initialize", {"protocolVersion": "2025-03-26"}).json()["result"]
    assert r["protocolVersion"] == "2025-03-26" and r["capabilities"] == {"tools": {}} and r["serverInfo"]["name"] == "sales0"
    assert rpc(mcp, "initialize", {"protocolVersion": "1999-01-01"}).json()["result"]["protocolVersion"] == "2025-06-18"


def test_notification_is_202_without_body(mcp: TestClient) -> None:
    r = rpc(mcp, "notifications/initialized", id_=None)
    assert r.status_code == 202 and r.content == b""


def test_bad_json_batch_and_unknown_method(mcp: TestClient) -> None:
    assert mcp.post("/mcp", content=b"{", headers=AUTH).status_code == 400
    assert mcp.post("/mcp", json=[{"jsonrpc": "2.0", "id": 1, "method": "ping"}], headers=AUTH).status_code == 400
    assert rpc(mcp, "nope").json()["error"]["code"] == -32601


def test_tools_list_all_read_only_with_schema(mcp: TestClient) -> None:
    tools = rpc(mcp, "tools/list").json()["result"]["tools"]
    assert {t["name"] for t in tools} == {"pipeline_summary", "list_pipeline", "due_follow_ups", "search_companies"}
    for t in tools:
        assert t["annotations"] == {"readOnlyHint": True}
        assert t["inputSchema"]["type"] == "object" and t["description"]
        assert not {"audience", "conversation", "asker_slack_id"} & set(t["inputSchema"]["properties"])


def call(mcp: TestClient, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    return rpc(mcp, "tools/call", {"name": name, "arguments": args or {}}).json()["result"]


def test_tool_calls_happy_path(mcp: TestClient) -> None:
    with session_scope() as db:
        companies.get_or_create(db, "Acme Ltd", city="Pune")
    s = call(mcp, "pipeline_summary")
    assert s["isError"] is False and "prospects_by_stage" in s["structuredContent"]
    import json

    assert json.loads(s["content"][0]["text"]) == s["structuredContent"]
    assert "columns" in call(mcp, "list_pipeline", {"kind": "leads", "limit": 5})["structuredContent"]
    assert call(mcp, "due_follow_ups")["structuredContent"]["overdue"] == []
    found = call(mcp, "search_companies", {"q": "acme"})["structuredContent"]
    assert found["total"] == 1 and found["companies"][0]["name"] == "Acme Ltd"


def test_tool_errors_are_results_not_rpc_errors(mcp: TestClient) -> None:
    for name, args in (("nope", {}), ("list_pipeline", {"kind": "deals"}), ("list_pipeline", {"stage": "zzz"}), ("search_companies", {"limit": 0})):
        body = rpc(mcp, "tools/call", {"name": name, "arguments": args}).json()
        assert "error" not in body and body["result"]["isError"] is True
