"""POST /mcp: bearer auth (disabled when unset), the JSON-RPC handshake, and the read-only tools.

Every tools/call needs a valid X-Zer0-Identity (tests/integration/web/test_zer0_mcp.py covers that); here a fake Zer0
issuer mints an admin identity for each call."""

from __future__ import annotations

from typing import Any

import pytest
from fastapi.testclient import TestClient

from sales0.config import reset_settings
from sales0.db.engine import session_scope
from sales0.services.crm import companies
from tests.support.fake_zer0 import ISSUER, TENANT, FakeZer0

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}


_ZER0: list[FakeZer0] = []


def _with_zer0(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeZer0()
    fake.install(monkeypatch)
    monkeypatch.setenv("SALES0_ZER0_ISSUER", ISSUER)
    monkeypatch.setenv("SALES0_ZER0_TENANT", TENANT)
    _ZER0[:] = [fake]


def rpc(client: TestClient, method: str, params: dict[str, Any] | None = None, *, id_: int | None = 1, headers=AUTH):  # noqa: ANN001
    if method == "tools/call" and headers is AUTH and _ZER0:
        headers = {**AUTH, "X-Zer0-Identity": _ZER0[0].mint(roles=["admin"])}
    body: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
    if id_ is not None:
        body["id"] = id_
    if params is not None:
        body["params"] = params
    return client.post("/mcp", json=body, headers=headers)


@pytest.fixture
def mcp(monkeypatch: pytest.MonkeyPatch, db_url: str):  # noqa: ANN001, ARG001
    monkeypatch.setenv("SALES0_MCP_TOKEN", f"old-{'o' * 36},{TOKEN}")
    _with_zer0(monkeypatch)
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


def test_tools_list_read_tools_read_only_with_schema(mcp: TestClient) -> None:
    from sales0.mcp.write_tools import WRITE_TOOLS

    writes = {t.name for t in WRITE_TOOLS}  # covered by test_mcp_writes.py
    tools = [t for t in rpc(mcp, "tools/list").json()["result"]["tools"] if t["name"] not in writes]
    assert {t["name"] for t in tools} == {"pipeline_summary", "list_pipeline", "due_follow_ups", "search_companies",
                                          "company_details", "outreach_status"}
    for t in tools:
        assert t["annotations"] == {"readOnlyHint": True}
        assert t["inputSchema"]["type"] == "object" and t["description"]
        assert not {"audience", "conversation", "asker_slack_id"} & set(t["inputSchema"]["properties"])
        assert "url" in t["description"]  # Zer0's model is told the results carry app links
        flag = t["inputSchema"]["properties"].get("include_contact_details")
        assert (flag is not None) == (t["name"] in ("company_details", "outreach_status"))
        if flag:
            assert flag["default"] is False and "PERSONAL DATA" in flag["description"] and "personal data" in t["description"]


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


# ---------------------------------------------------------------------- richer reads (SMA-104)
BASE = "https://sales.example.com"
BODY = "SECRET-BODY-TEXT do not leak"


@pytest.fixture
def linked(monkeypatch: pytest.MonkeyPatch, db_url: str):  # noqa: ANN001, ARG001
    monkeypatch.setenv("SALES0_MCP_TOKEN", TOKEN)
    monkeypatch.setenv("SALES0_PUBLIC_URL", BASE + "/")
    _with_zer0(monkeypatch)
    reset_settings()
    from sales0.web.app import create_app

    with TestClient(create_app()) as c:
        yield c


def seed() -> dict[str, int]:
    """Acme (owner Priya, high priority, one person, a note, an overdue follow-up, a draft and a replied e-mail) and Globex."""
    from datetime import timedelta

    from sales0.clock import local_today, utcnow
    from sales0.config import get_settings
    from sales0.db.models import OutreachMessage
    from sales0.services.crm import followups, lifecycle, priority, prospects, timeline
    from sales0.services.crm.actor import TEAM
    from sales0.services.team import members

    with session_scope() as db:
        priya = members.add_member(db, "Priya Nair", "priya@team.example")
        ravi = members.add_member(db, "Ravi Rao", "ravi@team.example")
        p = prospects.create_manual(db, name="Asha Rao", company="Acme Ltd", email="asha@acme.example", phone="+91 98765 43210")
        other = prospects.create_manual(db, name="Bela Shah", company="Globex", source="import")
        assert p.company_id and other.company_id
        lifecycle.set_owner(db, p.company_id, priya.id)
        lifecycle.add_person(db, p.company_id, full_name="Dev Mehta", email="dev@acme.example", title="HR Head", role="decision maker")
        priority.set_priority(db, p.id, "high", actor=TEAM)
        timeline.add_note(db, subject_type="company", subject_id=p.company_id, body="Call asha@acme.example or +91 98765 43210 on Monday", actor=TEAM)
        today = local_today(get_settings().tz)
        fu = followups.add_custom(db, prospect_id=p.id, due_on=today - timedelta(days=2), note="Send the deck", assignee_member_id=priya.id)
        common = {"connection_email": priya.email, "from_addr": priya.email, "to_addrs": "asha@acme.example", "body": BODY,
                  "prospect_id": p.id}
        draft = OutreachMessage(member_id=priya.id, subject="Workshop for Acme", state="draft", **common)
        sent = OutreachMessage(member_id=ravi.id, subject="Following up", state="sent", sent_at=utcnow(), reply_status="replied",
                               last_reply_at=utcnow(), company_id=p.company_id, **common)
        db.add_all([draft, sent])
        db.flush()
        return {"acme": p.company_id, "globex": other.company_id, "prospect": p.id, "follow_up": fu.id, "draft": draft.id,
                "sent": sent.id, "priya": priya.id}


def urls_in(value: Any) -> list[str]:
    if isinstance(value, dict):
        return [v for k, v in value.items() if k.endswith("url") and isinstance(v, str) and v.startswith(BASE)] + [
            u for v in value.values() for u in urls_in(v)]
    if isinstance(value, list):
        return [u for v in value for u in urls_in(v)]
    return []


def ok(mcp: TestClient, name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    result = call(mcp, name, args)
    assert result["isError"] is False, result
    assert BODY not in result["content"][0]["text"]  # an e-mail body is never returned
    return result["structuredContent"]


def err(mcp: TestClient, name: str, args: dict[str, Any]) -> str:
    result = call(mcp, name, args)
    assert result["isError"] is True and "structuredContent" not in result, result
    import json

    return json.loads(result["content"][0]["text"])["error"]


def test_every_record_links_into_the_app_and_the_pages_exist(linked: TestClient) -> None:
    ids = seed()
    company_url = f"{BASE}/companies/{ids['acme']}"
    found = ok(linked, "search_companies", {"q": "acme"})
    assert found["url"] == f"{BASE}/companies" and found["companies"][0]["url"] == company_url
    board = ok(linked, "list_pipeline", {"q": "asha"})
    assert board["url"] == f"{BASE}/pipeline?tab=prospects"
    assert [c["url"] for col in board["columns"] for c in col["cards"]] == [company_url]
    due = ok(linked, "due_follow_ups")
    assert due["overdue"][0]["url"] == company_url and due["overdue"][0]["id"] == ids["follow_up"]
    detail = ok(linked, "company_details", {"company_id": ids["acme"]})
    assert detail["url"] == company_url and detail["next_follow_up"]["url"] == company_url
    assert all(p["url"] == f"{BASE}/contacts/{p['id']}" for p in detail["people"]) and detail["people"]
    assert {e["url"] for e in detail["emails"]["recent"]} == {f"{BASE}/outreach/messages/{ids[k]}" for k in ("draft", "sent")}
    out = ok(linked, "outreach_status")
    assert out["url"] == f"{BASE}/outreach" and out["waiting"]["emails"][0]["url"] == f"{BASE}/outreach/messages/{ids['draft']}"
    assert out["waiting"]["emails"][0]["company_url"] == company_url
    assert ok(linked, "pipeline_summary")["url"] == f"{BASE}/pipeline"
    seen = {u for part in (found, board, due, detail, out) for u in urls_in(part)}
    assert len(seen) >= 7
    for url in seen:  # every link is a real page of this app
        assert linked.get(url.removeprefix(BASE)).status_code == 200, url


def test_no_url_field_without_a_public_url(mcp: TestClient) -> None:
    ids = seed()
    for name, args in (("pipeline_summary", {}), ("list_pipeline", {}), ("due_follow_ups", {}), ("search_companies", {}),
                       ("company_details", {"company_id": ids["acme"]}), ("outreach_status", {})):
        text = call(mcp, name, args)["content"][0]["text"]
        assert '"isError"' not in text and 'url"' not in text.replace('"linkedin_url"', ""), name


def test_company_details_happy_path_hides_contact_details_by_default(linked: TestClient) -> None:
    ids = seed()
    d = ok(linked, "company_details", {"name": "acme ltd"})
    assert (d["id"], d["name"], d["stage"], d["owner"], d["priority"]) == (ids["acme"], "Acme Ltd", "prospect", "Priya Nair", "high")
    people = {p["name"]: p for p in d["people"]}
    assert people["Dev Mehta"]["title"] == "HR Head" and people["Dev Mehta"]["role"] == "decision maker"
    assert d["people_total"] == len(d["people"]) == 2 and d["contact_details_included"] is False
    assert all(not {"email", "phone", "linkedin_url"} & set(p) for p in d["people"])
    assert d["next_follow_up"]["due_on"] < d["last_touch"]["last_activity_at"][:10] and d["next_follow_up"]["overdue"] is True
    assert d["next_follow_up"]["assignee"] == "Priya Nair" and d["open_follow_ups_total"] == 1
    assert d["last_touch"]["last_email_sent_at"] and d["last_touch"]["days_since_last_activity"] == 0
    assert d["stage_history"] and all(h["kind"] in ("created", "stage_change", "lead_created", "lead_stage", "client_created")
                                      for h in d["stage_history"])
    note = next(a for a in d["recent_activity"] if a["kind"] == "note")
    assert note["text"] == "Call [email hidden] or [phone hidden] on Monday"
    assert d["emails"]["total"] == 2 and d["emails"]["replied"] == 1 and d["emails"]["by_state"] == {"draft": 1, "sent": 1}
    assert {e["subject"] for e in d["emails"]["recent"]} == {"Workshop for Acme", "Following up"}
    import json

    assert "acme.example" not in json.dumps(d) and "98765" not in json.dumps(d)
    assert len(ok(linked, "company_details", {"company_id": ids["acme"], "limit": 1})["recent_activity"]) == 1


def test_company_details_contact_details_only_on_request(linked: TestClient) -> None:
    ids = seed()
    d = ok(linked, "company_details", {"company_id": ids["acme"], "include_contact_details": True})
    people = {p["name"]: p for p in d["people"]}
    assert people["Dev Mehta"]["email"] == "dev@acme.example" and people["Asha Rao"]["phone"]
    assert d["contact_details_included"] is True
    assert "asha@acme.example" in next(a for a in d["recent_activity"] if a["kind"] == "note")["text"]


def test_company_details_errors(linked: TestClient) -> None:
    seed()
    with session_scope() as db:
        companies.get_or_create(db, "Acme Labs")
    assert "company_id or name" in err(linked, "company_details", {})
    assert "No company with company_id 99999" in err(linked, "company_details", {"company_id": 99999})
    assert "No company matches" in err(linked, "company_details", {"name": "zzz-nobody"})
    many = err(linked, "company_details", {"name": "acme"})
    assert "Acme Ltd (company_id" in many and "Acme Labs (company_id" in many
    assert "positive integer" in err(linked, "company_details", {"company_id": "7"})
    assert "true or false" in err(linked, "company_details", {"company_id": 1, "include_contact_details": "yes"})


def names(board: dict[str, Any]) -> set[str]:
    return {c["name"] for col in board["columns"] for c in col["cards"]}


def test_list_pipeline_filters(linked: TestClient) -> None:
    from datetime import timedelta

    seed()
    both = {"Asha Rao", "Bela Shah"}
    assert names(ok(linked, "list_pipeline")) == both
    assert names(ok(linked, "list_pipeline", {"owner": "priya"})) == {"Asha Rao"}
    assert names(ok(linked, "list_pipeline", {"owner": "Ravi Rao"})) == set()
    assert names(ok(linked, "list_pipeline", {"priority": "high"})) == {"Asha Rao"}
    assert names(ok(linked, "list_pipeline", {"priority": "none"})) == {"Bela Shah"}
    assert names(ok(linked, "list_pipeline", {"source": "import"})) == {"Bela Shah"}
    from sales0.clock import local_today
    from sales0.config import get_settings

    today = local_today(get_settings().tz)  # the app's day, not the machine's (they differ just after midnight)
    recent = {"from": (today - timedelta(days=2)).isoformat(), "to": (today + timedelta(days=2)).isoformat()}
    assert names(ok(linked, "list_pipeline", recent)) == both
    assert names(ok(linked, "list_pipeline", {"to": (today - timedelta(days=3)).isoformat()})) == set()
    assert names(ok(linked, "list_pipeline", {"to": today.isoformat()})) == set()  # `to` is exclusive: today is out
    assert names(ok(linked, "list_pipeline", {"to": (today + timedelta(days=1)).isoformat()})) == both
    assert names(ok(linked, "list_pipeline", {"from": (today + timedelta(days=3)).isoformat()})) == set()
    assert names(ok(linked, "list_pipeline", {"from": f"{today - timedelta(days=1)}T00:00:00Z"})) == both  # a date-time works too
    assert ok(linked, "list_pipeline", {"kind": "leads", "owner": "priya", "priority": "high", **recent})["kind"] == "leads"
    card = next(c for col in ok(linked, "list_pipeline", {"q": "bela"})["columns"] for c in col["cards"])
    assert card["source"] == "import" and card["added_on"]


def test_search_companies_filters(linked: TestClient) -> None:
    from datetime import date, timedelta

    seed()

    def found(args: dict[str, Any]) -> set[str]:
        return {c["name"] for c in ok(linked, "search_companies", args)["companies"]}

    assert found({}) == {"Acme Ltd", "Globex"}
    assert found({"owner": "Priya Nair"}) == {"Acme Ltd"}
    assert found({"priority": "high"}) == {"Acme Ltd"} and found({"priority": "none"}) == {"Globex"}
    assert found({"stage": "prospect"}) == {"Acme Ltd", "Globex"} and found({"stage": "client"}) == set()
    today = date.today()
    assert found({"from": (today - timedelta(days=2)).isoformat()}) == {"Acme Ltd", "Globex"}
    assert found({"to": (today - timedelta(days=3)).isoformat()}) == set()


def test_due_follow_ups_filters(linked: TestClient) -> None:
    from datetime import date, timedelta

    seed()
    assert ok(linked, "due_follow_ups", {"owner": "priya"})["overdue_total"] == 1
    assert ok(linked, "due_follow_ups", {"owner": "ravi"})["overdue_total"] == 0  # assigned to Priya, not Ravi
    today = date.today()
    assert ok(linked, "due_follow_ups", {"from": (today - timedelta(days=4)).isoformat()})["overdue_total"] == 1
    gone = ok(linked, "due_follow_ups", {"to": (today - timedelta(days=5)).isoformat()})
    assert gone["overdue_total"] == 0 and gone["overdue"] == []
    row = ok(linked, "due_follow_ups")["overdue"][0]
    assert row["assignee"] == "Priya Nair" and row["note"] == "Send the deck" and row["overdue"] is True


def test_outreach_status_metadata_only(linked: TestClient) -> None:
    from datetime import date, timedelta

    ids = seed()
    out = ok(linked, "outreach_status")
    assert {k: out[k]["total"] for k in ("waiting", "sent", "replied", "failed")} == {"waiting": 1, "sent": 1, "replied": 1, "failed": 0}
    draft = out["waiting"]["emails"][0]
    assert (draft["id"], draft["subject"], draft["sender"], draft["state"]) == (ids["draft"], "Workshop for Acme", "Priya Nair", "draft")
    assert draft["company"] == "Acme Ltd" and draft["company_id"] == ids["acme"]  # resolved through the prospect
    assert out["replied"]["emails"][0]["reply_status"] == "replied" and out["replied"]["emails"][0]["last_reply_at"]
    assert "to" not in draft and "body" not in draft and out["contact_details_included"] is False
    import json

    assert "acme.example" not in json.dumps(out) and "team.example" not in json.dumps(out)
    assert ok(linked, "outreach_status", {"include_contact_details": True})["waiting"]["emails"][0]["to"] == "asha@acme.example"
    mine = ok(linked, "outreach_status", {"owner": "priya"})
    assert (mine["waiting"]["total"], mine["sent"]["total"]) == (1, 0)
    old = ok(linked, "outreach_status", {"to": (date.today() - timedelta(days=3)).isoformat()})
    assert (old["waiting"]["total"], old["sent"]["total"], old["replied"]["total"]) == (0, 0, 0)
    assert ok(linked, "outreach_status", {"limit": 1})["sent"]["shown"] == 1


def test_new_filter_errors_are_tool_errors(linked: TestClient) -> None:
    seed()
    assert "Team members: Admin, Priya Nair, Ravi Rao" in err(linked, "list_pipeline", {"owner": "nobody"})
    assert "more than one" in err(linked, "search_companies", {"owner": "r"})  # pRiya, Ravi
    assert "priority must be one of" in err(linked, "list_pipeline", {"priority": "urgent"})
    assert "source must be one of" in err(linked, "list_pipeline", {"source": "fax"})
    assert "stage must be one of" in err(linked, "search_companies", {"stage": "deal"})
    assert "from must be an ISO 8601 date" in err(linked, "search_companies", {"from": "last week"})
    assert "from must be before to" in err(linked, "outreach_status", {"from": "2026-02-01", "to": "2026-01-01"})
    assert "from must be before to" in err(linked, "outreach_status", {"from": "2026-02-01", "to": "2026-02-01"})
    assert "to must be an ISO 8601 date" in err(linked, "due_follow_ups", {"to": "soon"})
    # the old names are refused with the new ones, never silently ignored
    assert "date_from -> from" in err(linked, "search_companies", {"date_from": "2026-01-01"})
    assert "due_to -> to" in err(linked, "due_follow_ups", {"due_to": "2026-01-01"})
    assert "owner" in err(linked, "outreach_status", {"owner": "nobody"})
    assert "true or false" in err(linked, "outreach_status", {"include_contact_details": 1})


def test_list_tools_say_total_and_truncated(linked: TestClient) -> None:
    """Agent standard: every list result has `total` (all matches) and `truncated` (more matched than returned)."""
    seed()
    one = ok(linked, "search_companies", {"limit": 1})
    assert (one["total"], len(one["companies"]), one["truncated"]) == (2, 1, True)
    every = ok(linked, "search_companies")
    assert (every["total"], every["truncated"]) == (2, False)
    board = ok(linked, "list_pipeline", {"limit": 1})
    assert board["total"] == 2 and board["total"] == sum(c["total"] for c in board["columns"])
    assert board["truncated"] is any(c["total"] > len(c["cards"]) for c in board["columns"])
    assert all(c["truncated"] is (c["total"] > c["shown"]) for c in board["columns"])
    assert ok(linked, "list_pipeline")["truncated"] is False
    due = ok(linked, "due_follow_ups")
    assert due["total"] == due["overdue_total"] + due["due_today_total"] and due["truncated"] is False
    out = ok(linked, "outreach_status", {"limit": 1})
    assert out["truncated"] is False and all(out[k]["truncated"] is False for k in ("waiting", "sent", "replied", "failed"))
