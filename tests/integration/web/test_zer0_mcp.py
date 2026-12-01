"""POST /mcp with X-Zer0-Identity (contract A) against a local fake Zer0 issuer: verification, tenant, roles, the
REQUIRE_IDENTITY switch, contact details for editors only, and the token never logged."""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
import structlog
from fastapi.testclient import TestClient

from sales0.config import reset_settings
from sales0.db.engine import session_scope
from sales0.services.crm import companies
from sales0.web.routes import mcp as mcp_route
from tests.support.fake_zer0 import ISSUER, TENANT, FakeZer0, rsa_key

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeZer0:
    f = FakeZer0()
    f.install(monkeypatch)
    return f


@pytest.fixture
def make_mcp(db_url: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., TestClient]]:  # noqa: ARG001
    opened: list[TestClient] = []

    def _make(*, zer0: bool = True, require: bool = False) -> TestClient:
        monkeypatch.setenv("SALES0_MCP_TOKEN", TOKEN)
        if zer0:
            monkeypatch.setenv("SALES0_ZER0_ISSUER", ISSUER)
            monkeypatch.setenv("SALES0_ZER0_TENANT", TENANT)
        monkeypatch.setenv("SALES0_REQUIRE_IDENTITY", "true" if require else "false")
        reset_settings()
        from sales0.web.app import create_app

        c = TestClient(create_app())
        c.__enter__()
        opened.append(c)
        return c

    yield _make
    for c in opened:
        c.__exit__(None, None, None)


def call(c: TestClient, name: str, args: dict[str, Any] | None = None, identity: str | None = None) -> dict[str, Any]:
    headers = dict(AUTH)
    if identity is not None:
        headers["X-Zer0-Identity"] = identity
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args or {}}}
    r = c.post("/mcp", json=body, headers=headers)
    assert r.status_code == 200 and "error" not in r.json()  # refusals are tool results, never JSON-RPC errors
    return r.json()["result"]


def error_text(result: dict[str, Any]) -> str:
    assert result["isError"] is True
    return json.loads(result["content"][0]["text"])["error"]


@pytest.fixture
def acme() -> int:
    with session_scope() as db:
        return companies.get_or_create(db, "Acme Ltd", city="Pune").id


def test_valid_viewer_token_reads(make_mcp, fake: FakeZer0, acme: int) -> None:  # noqa: ANN001, ARG001
    c = make_mcp()
    r = call(c, "search_companies", {"q": "acme"}, fake.mint(roles=["viewer"]))
    assert r["isError"] is False and r["structuredContent"]["total"] == 1


def test_header_missing_require_false_is_legacy(make_mcp, fake: FakeZer0, acme: int) -> None:  # noqa: ANN001, ARG001
    c = make_mcp(require=False)
    with structlog.testing.capture_logs() as logs:
        r = call(c, "company_details", {"company_id": acme, "include_contact_details": True})
    assert r["isError"] is False and r["structuredContent"]["contact_details_included"] is True  # as before
    assert any(e.get("decision") == "allowed_no_identity" and e.get("identity") == "no identity" for e in logs)


def test_header_missing_require_true_is_refused(make_mcp, fake: FakeZer0) -> None:  # noqa: ANN001, ARG001
    c = make_mcp(require=True)
    assert error_text(call(c, "pipeline_summary")) == mcp_route.NEEDS_IDENTITY
    assert call(c, "pipeline_summary", identity=fake.mint())["isError"] is False


def test_header_present_is_enforced_even_when_not_required(make_mcp, fake: FakeZer0) -> None:  # noqa: ANN001, ARG001
    c = make_mcp(require=False)
    now = int(time.time())
    cases = {
        "audience": fake.mint(aud="tools0"),
        "issuer": fake.mint(iss="https://evil.test"),
        "expired": fake.mint(iat=now - 600, exp=now - 300),
        "signature": fake.mint(key=rsa_key(3)),
        "malformed": "not-a-jwt",
        "typ": fake.mint(typ="something-else"),
    }
    for why, tok in cases.items():
        msg = error_text(call(c, "pipeline_summary", identity=tok))
        assert "could not be verified" in msg, why


def test_wrong_tenant_refused(make_mcp, fake: FakeZer0) -> None:  # noqa: ANN001, ARG001
    c = make_mcp()
    assert error_text(call(c, "pipeline_summary", identity=fake.mint(tenant="othercorp"))) == mcp_route.WRONG_TENANT


def test_missing_role_refused(make_mcp, fake: FakeZer0) -> None:  # noqa: ANN001, ARG001
    c = make_mcp()
    for roles in ([], ["owner"]):
        assert error_text(call(c, "pipeline_summary", identity=fake.mint(roles=roles))) == mcp_route.NO_ACCESS
    assert mcp_route.NO_ACCESS == "You don't have access to sales0. Ask a Zer0 admin."


def test_viewer_vs_editor_for_contact_details(make_mcp, fake: FakeZer0, acme: int) -> None:  # noqa: ANN001
    c = make_mcp()
    viewer, editor, admin = (fake.mint(roles=[r]) for r in ("viewer", "editor", "admin"))
    for tool, args in (("company_details", {"company_id": acme}), ("outreach_status", {})):
        assert call(c, tool, args, viewer)["isError"] is False  # without contact details a viewer may read
        assert error_text(call(c, tool, {**args, "include_contact_details": True}, viewer)) == mcp_route.NEEDS_EDITOR
        for tok in (editor, admin):
            r = call(c, tool, {**args, "include_contact_details": True}, tok)
            assert r["isError"] is False and r["structuredContent"]["contact_details_included"] is True


def test_unknown_kid_refetches_jwks(make_mcp, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_mcp()
    assert call(c, "pipeline_summary", identity=fake.mint())["isError"] is False
    fetched = fake.jwks_fetches
    fake.rotate("k2")
    assert call(c, "pipeline_summary", identity=fake.mint())["isError"] is False
    assert fake.jwks_fetches == fetched + 1


def test_tools_list_and_initialize_unaffected_by_identity(make_mcp, fake: FakeZer0) -> None:  # noqa: ANN001, ARG001
    c = make_mcp(require=True)
    for method in ("initialize", "tools/list", "ping"):
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method}, headers={**AUTH, "X-Zer0-Identity": "junk"})
        assert r.status_code == 200 and "result" in r.json()


def test_bearer_still_required_with_identity(make_mcp, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_mcp()
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "pipeline_summary", "arguments": {}}}
    assert c.post("/mcp", json=body, headers={"X-Zer0-Identity": fake.mint(roles=["admin"])}).status_code == 401


def test_identity_ignored_when_zer0_not_configured(make_mcp, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_mcp(zer0=False)
    assert call(c, "pipeline_summary", identity=fake.mint(aud="tools0"))["isError"] is False
    assert fake.jwks_fetches == 0


def test_token_never_logged_and_decisions_are(make_mcp, fake: FakeZer0) -> None:  # noqa: ANN001
    c = make_mcp()
    good, bad = fake.mint(roles=["viewer"]), fake.mint(tenant="othercorp")
    with structlog.testing.capture_logs() as logs:
        call(c, "pipeline_summary", identity=good)
        call(c, "pipeline_summary", identity=bad)
        call(c, "company_details", {"name": "x", "include_contact_details": True}, good)
    dumped = json.dumps(logs, default=str)
    for tok in (good, bad):
        assert tok not in dumped and tok.split(".")[2] not in dumped
    decisions = [(e.get("tool"), e.get("decision"), e.get("sub"), e.get("tenant")) for e in logs if e.get("event") == "mcp_tool_call"]
    assert ("pipeline_summary", "allowed", "u_8f3a01", TENANT) in decisions
    assert ("pipeline_summary", "refused_tenant", None, None) in decisions
    assert any(d[1] == "refused_contact_details" for d in decisions)
