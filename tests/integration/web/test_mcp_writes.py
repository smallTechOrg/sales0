"""POST /mcp write tools (SMA-105) against a local fake Zer0 issuer: each tool's happy path through the real services,
viewer / no identity / no team member refused, bad ids as isError results, idempotent repeats, attribution to the
asker's team member, the audit line, and drafts never sent."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
import structlog
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from sales0.clock import local_today
from sales0.config import get_settings, reset_settings
from sales0.db.engine import session_scope
from sales0.db.models import Company, FollowUp, FollowUpNote, OutreachMessage, Prospect, TimelineEvent
from sales0.llm import set_llm_client
from sales0.mcp.write_tools import WRITE_TOOLS
from sales0.services.crm import followups, lifecycle, prospects
from sales0.services.team import members
from sales0.web.routes import mcp as mcp_route
from tests.support.fake_llm import FakeLLMClient
from tests.support.fake_zer0 import ISSUER, TENANT, FakeZer0

TOKEN = "t" * 40
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BASE = "https://sales.example.com"
DRAFT = {"subject": "Workshops for Acme", "body": "Hello Asha,\n\nA short note about workshops for Acme Ltd.\n\nBest regards,\nPriya Rao"}
WRITE_NAMES = {t.name for t in WRITE_TOOLS}


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeZer0:
    f = FakeZer0()
    f.install(monkeypatch)
    return f


@pytest.fixture
def mcp(db_url: str, monkeypatch: pytest.MonkeyPatch, fake: FakeZer0) -> Iterator[TestClient]:  # noqa: ARG001
    monkeypatch.setenv("SALES0_MCP_TOKEN", TOKEN)
    monkeypatch.setenv("SALES0_ZER0_ISSUER", ISSUER)
    monkeypatch.setenv("SALES0_ZER0_TENANT", TENANT)
    monkeypatch.setenv("SALES0_PUBLIC_URL", BASE)
    reset_settings()
    set_llm_client(FakeLLMClient(responder=lambda req: dict(DRAFT)))
    from sales0.web.app import create_app

    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def world() -> dict[str, int]:
    """Priya (the fake identity's e-mail) is a team member; Acme is a New prospect with a person (e-mail on file)."""
    with session_scope() as db:
        priya = members.add_member(db, "Priya Rao", "priya@smalltech.in")
        ravi = members.add_member(db, "Ravi Iyer", "ravi@smalltech.in")
        p = prospects.create_manual(db, name="Asha Rao", company="Acme Ltd", email="asha@acme.example")
        assert p.company_id
        person = lifecycle.add_person(db, p.company_id, full_name="Dev Mehta", email="dev@acme.example", title="HR Head")
        from sales0.services.crm import companies

        bare = companies.get_or_create(db, "Lonely Co")
        return {"priya": priya.id, "ravi": ravi.id, "acme": p.company_id, "prospect": p.id, "dev": person.id, "lonely": bare.id}


def call(c: TestClient, name: str, args: dict[str, Any], identity: str | None) -> dict[str, Any]:
    headers = dict(AUTH)
    if identity is not None:
        headers["X-Zer0-Identity"] = identity
    r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}},
               headers=headers)
    assert r.status_code == 200 and "error" not in r.json()  # refusals are tool results, never JSON-RPC errors
    return r.json()["result"]


def ok(c: TestClient, name: str, args: dict[str, Any], identity: str) -> dict[str, Any]:
    result = call(c, name, args, identity)
    assert result["isError"] is False, result
    return result["structuredContent"]


def err(c: TestClient, name: str, args: dict[str, Any], identity: str | None) -> str:
    result = call(c, name, args, identity)
    assert result["isError"] is True and "structuredContent" not in result, result
    return json.loads(result["content"][0]["text"])["error"]


def today() -> Any:
    return local_today(get_settings().tz)


# ---------------------------------------------------------------------- listing
def test_tools_list_marks_writes_without_read_only_hint(mcp: TestClient) -> None:
    tools = {t["name"]: t for t in mcp.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}, headers=AUTH)
             .json()["result"]["tools"]}
    assert WRITE_NAMES == {"move_company_stage", "add_note", "log_touch", "save_person", "create_follow_up", "snooze_follow_up",
                           "complete_follow_up", "draft_outreach_email"}
    for name, t in tools.items():
        props = t["inputSchema"]["properties"]
        if name in WRITE_NAMES:
            assert "readOnlyHint" not in t["annotations"]
            assert "asker_slack_id" in props and "WRITE" in t["description"]
        else:
            assert t["annotations"] == {"readOnlyHint": True} and "asker_slack_id" not in props


# ---------------------------------------------------------------------- the gate
def test_viewer_refused_for_every_write(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    viewer = fake.mint(roles=["viewer"])
    for name in WRITE_NAMES:
        assert err(mcp, name, {"company_id": world["acme"]}, viewer) == mcp_route.NEEDS_EDITOR_WRITE
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(TimelineEvent).where(TimelineEvent.actor_member_id == world["priya"])) == 0


def test_missing_identity_refused(mcp: TestClient, world: dict[str, int]) -> None:
    for name in WRITE_NAMES:
        assert err(mcp, name, {"company_id": world["acme"]}, None) == mcp_route.NEEDS_IDENTITY


def test_person_without_team_member_refused(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    stranger = fake.mint(roles=["editor"], sub="u_new", email="newbie@smalltech.in")
    msg = err(mcp, "add_note", {"company_id": world["acme"], "text": "hi"}, stranger)
    assert "not a sales0 team member" in msg
    with session_scope() as db:  # nothing created or linked by a write call
        assert members.get_member_by_email(db, "newbie@smalltech.in") is None
    with session_scope() as db:
        members.set_active(db, world["priya"], False)
    assert "deactivated" in err(mcp, "add_note", {"company_id": world["acme"], "text": "hi"}, fake.mint(roles=["editor"]))


def test_bad_ids_are_clear_errors(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    ed = fake.mint(roles=["editor"])
    assert "No company with company_id 99999" in err(mcp, "move_company_stage", {"company_id": 99999, "stage": "client"}, ed)
    assert "stage must be one of" in err(mcp, "move_company_stage", {"company_id": world["acme"], "stage": "heaven"}, ed)
    assert "No person with contact_id 4242" in err(mcp, "add_note", {"contact_id": 4242, "text": "x"}, ed)
    assert "No follow-up with follow_up_id 777" in err(mcp, "complete_follow_up", {"follow_up_id": 777}, ed)
    assert "No follow-up with follow_up_id 777" in err(mcp, "snooze_follow_up", {"follow_up_id": 777, "due_on": "2099-01-01"}, ed)
    assert "No follow-up with follow_up_id 777" in err(mcp, "draft_outreach_email", {"follow_up_id": 777}, ed)
    assert "follow_up_id must be a positive integer" in err(mcp, "complete_follow_up", {"follow_up_id": "abc"}, ed)
    assert "not in the pipeline" in err(mcp, "create_follow_up", {"company_id": world["lonely"], "due_on": "2099-01-01"}, ed)
    assert "due_on must be a date" in err(mcp, "create_follow_up", {"company_id": world["acme"], "due_on": "soon"}, ed)
    assert "text is required" in err(mcp, "add_note", {"company_id": world["acme"]}, ed)
    assert "is not at Lonely Co" in err(mcp, "create_follow_up", {"company_id": world["lonely"], "contact_id": world["dev"],
                                                                  "due_on": "2099-01-01"}, ed)


# ---------------------------------------------------------------------- 1. stage
def test_move_company_stage_attributed_and_idempotent(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    ed = fake.mint(roles=["editor"], slack_user_id="U123")
    with structlog.testing.capture_logs() as logs:
        out = ok(mcp, "move_company_stage", {"company_id": world["acme"], "stage": "lead:engaged", "reason": "Asked for a call",
                                             "asker_slack_id": "U123"}, ed)
    assert out["changed"] is True and out["previous_stage"] == "prospect:new" and out["stage"] == "lead:engaged"
    assert out["url"] == f"{BASE}/companies/{world['acme']}"
    with session_scope() as db:
        co = db.get(Company, world["acme"])
        assert co is not None and (co.stage, co.sub_status) == ("lead", "engaged")
        actors = set(db.scalars(select(TimelineEvent.actor_member_id).where(TimelineEvent.company_id == world["acme"],
                                                                            TimelineEvent.kind.in_(("lead_created", "stage_change")))))
        assert world["priya"] in actors
    audit = [e for e in logs if e.get("event") == "mcp_write"]
    assert audit == [{**audit[0], "tool": "move_company_stage", "sub": "u_8f3a01", "decision": "done", "member_id": world["priya"],
                      "company_id": world["acme"], "slack_user": "U123", "changed": True}]
    assert ed not in json.dumps(logs, default=str) and "Asked for a call" not in json.dumps(logs, default=str)
    again = ok(mcp, "move_company_stage", {"company_id": world["acme"], "stage": "lead:engaged"}, ed)
    assert again["changed"] is False and "already" in again["summary"]


def test_move_by_name_and_close(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    ed = fake.mint(roles=["admin"])
    out = ok(mcp, "move_company_stage", {"name": "Acme Ltd", "stage": "closed:not_interested", "reason": "Budget gone"}, ed)
    assert out["stage"] == "closed:not_interested" and out["company_id"] == world["acme"]


# ---------------------------------------------------------------------- 2. notes and touches
def test_add_note_on_company_and_person(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    ed = fake.mint(roles=["editor"])
    out = ok(mcp, "add_note", {"company_id": world["acme"], "text": "Budget approved for Q1"}, ed)
    assert out["changed"] is True and out["company_id"] == world["acme"] and out["url"].endswith(f"/companies/{world['acme']}")
    assert ok(mcp, "add_note", {"company_id": world["acme"], "text": "Budget approved for Q1"}, ed)["changed"] is False
    person = ok(mcp, "add_note", {"contact_id": world["dev"], "text": "Prefers WhatsApp"}, ed)
    assert person["contact_id"] == world["dev"] and person["url"] == f"{BASE}/contacts/{world['dev']}"
    with session_scope() as db:
        rows = db.execute(select(TimelineEvent.subject_type, TimelineEvent.actor, TimelineEvent.actor_member_id)
                          .where(TimelineEvent.kind == "note", TimelineEvent.body.in_(("Budget approved for Q1", "Prefers WhatsApp")))).all()
    assert sorted(rows) == [("company", "Priya Rao", world["priya"]), ("contact", "Priya Rao", world["priya"])]
    assert "not both" in err(mcp, "add_note", {"contact_id": world["dev"], "company_id": world["acme"], "text": "x"}, ed)


def test_save_person_adds_matches_and_updates_sma277(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    from sales0.db.models import Contact, ContactLink

    ed = fake.mint(roles=["editor"])
    out = ok(mcp, "save_person", {"name": "Lonely Co", "full_name": "Hetasi Mehta", "email": "Hetasi.Mehta@lonely.example",
                                  "phone": "+91 98765 43210", "title": "L&D Manager", "role": "Decision maker"}, ed)
    assert out["changed"] is True and out["company_id"] == world["lonely"] and "Added Hetasi Mehta at Lonely Co" in out["summary"]
    assert out["email"] == "hetasi.mehta@lonely.example" and out["title"] == "L&D Manager" and out["url"].endswith(f"/companies/{world['lonely']}")
    hid = out["contact_id"]
    with session_scope() as db:
        c = db.get(Contact, hid)
        assert c is not None and c.company_id == world["lonely"]
        link = db.scalar(select(ContactLink).where(ContactLink.contact_id == hid, ContactLink.entity_type == "company"))
        assert link is not None and link.entity_id == world["lonely"] and link.role == "Decision maker"
    # the same email again is the same person, not a duplicate
    again = ok(mcp, "save_person", {"company_id": world["lonely"], "full_name": "Hetasi Mehta", "email": "hetasi.mehta@lonely.example"}, ed)
    assert again["changed"] is False and again["contact_id"] == hid
    # update by contact_id: a new title and a new primary email
    upd = ok(mcp, "save_person", {"company_id": world["lonely"], "contact_id": hid, "title": "Head of L&D", "email": "hetasi@lonely.example"}, ed)
    assert upd["changed"] is True and upd["title"] == "Head of L&D" and upd["email"] == "hetasi@lonely.example"
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(Contact).where(Contact.full_name == "Hetasi Mehta")) == 1
    assert "at least full_name, email or linkedin_url" in err(mcp, "save_person", {"company_id": world["acme"], "title": "CEO"}, ed)
    assert "No person with contact_id 4242" in err(mcp, "save_person", {"company_id": world["acme"], "contact_id": 4242, "title": "x"}, ed)


def test_log_touch_records_the_contact(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    ed = fake.mint(roles=["editor"])
    out = ok(mcp, "log_touch", {"contact_id": world["dev"], "how": "call", "text": "Called Dev, wants the deck"}, ed)
    assert out["changed"] is True and out["company_id"] == world["acme"] and out["contact_id"] == world["dev"]
    assert out["contacted_at"] and out["how"] == "call" and out["url"].endswith(f"/companies/{world['acme']}")
    assert ok(mcp, "log_touch", {"contact_id": world["dev"], "how": "call", "text": "Called Dev, wants the deck"}, ed)["changed"] is False
    with session_scope() as db:
        notes = list(db.scalars(select(FollowUpNote)))
        assert len(notes) == 1 and notes[0].actor_member_id == world["priya"] and notes[0].structured_by == "person"
        assert db.scalar(select(func.count()).select_from(FollowUp).where(FollowUp.kind == "custom")) == 0  # no next follow-up
    assert "how must be one of" in err(mcp, "log_touch", {"company_id": world["acme"], "how": "pigeon", "text": "hello"}, ed)
    future = (today() + timedelta(days=3)).isoformat()
    assert "future" in err(mcp, "log_touch", {"company_id": world["acme"], "how": "call", "text": "hello", "happened_on": future}, ed)


# ---------------------------------------------------------------------- 3. follow-ups
def test_follow_up_create_snooze_complete(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    ed = fake.mint(roles=["editor"])
    due = today() + timedelta(days=2)
    args = {"company_id": world["acme"], "due_on": due.isoformat(), "note": "Send the deck", "channel": "whatsapp",
            "assignee": "Ravi", "contact_id": world["dev"]}
    out = ok(mcp, "create_follow_up", args, ed)
    fid = out["follow_up_id"]
    assert out["changed"] is True and out["follow_up"]["assignee"] == "Ravi Iyer" and out["follow_up"]["planned_channel"] == "whatsapp"
    same = ok(mcp, "create_follow_up", args, ed)
    assert same["changed"] is False and same["follow_up_id"] == fid and "already exists" in same["summary"]
    with session_scope() as db:
        f = db.get(FollowUp, fid)
        assert f is not None and f.created_by_member_id == world["priya"] and f.assignee_member_id == world["ravi"]

    later = today() + timedelta(days=9)
    s = ok(mcp, "snooze_follow_up", {"follow_up_id": fid, "due_on": later.isoformat()}, ed)
    assert s["changed"] is True and s["previous_due_on"] == due.isoformat() and s["follow_up"]["due_on"] == later.isoformat()
    assert ok(mcp, "snooze_follow_up", {"follow_up_id": fid, "due_on": later.isoformat()}, ed)["changed"] is False
    assert "today or later" in err(mcp, "snooze_follow_up", {"follow_up_id": fid, "due_on": "2001-01-01"}, ed)

    d = ok(mcp, "complete_follow_up", {"follow_up_id": fid, "channel": "call", "note": "Done, deck sent"}, ed)
    assert d["changed"] is True and d["url"] == f"{BASE}/companies/{world['acme']}"
    again = ok(mcp, "complete_follow_up", {"follow_up_id": fid}, ed)
    assert again["changed"] is False and "already done" in again["summary"]
    assert "already done" in err(mcp, "snooze_follow_up", {"follow_up_id": fid, "due_on": later.isoformat()}, ed)
    with session_scope() as db:
        f = db.get(FollowUp, fid)
        assert f is not None and f.done_at is not None and f.channel == "call" and f.done_actor == "Priya Rao"


# ---------------------------------------------------------------------- 4. drafts
def test_draft_first_email_is_a_draft_never_sent(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    ed = fake.mint(roles=["editor"])
    out = ok(mcp, "draft_outreach_email", {"company_id": world["acme"]}, ed)
    assert out["changed"] is True and out["state"] == "draft" and out["sent"] is False
    assert out["url"] == f"{BASE}/outreach/messages/{out['message_id']}" and out["company_url"].endswith(f"/companies/{world['acme']}")
    assert DRAFT["body"] not in json.dumps(out)  # the draft text is never returned
    with session_scope() as db:
        msg = db.get(OutreachMessage, out["message_id"])
        assert msg is not None and msg.member_id == world["priya"] and msg.state == "draft" and msg.sent_at is None
        assert msg.prospect_id == world["prospect"] and "asha@acme.example" in msg.to_addrs
    again = ok(mcp, "draft_outreach_email", {"name": "Acme Ltd"}, ed)
    assert again["changed"] is False and again["message_id"] == out["message_id"]


def test_draft_follow_up_email_and_refusal_reason(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:
    ed = fake.mint(roles=["editor"])
    with session_scope() as db:
        prospects.log_contact(db, world["prospect"], channel="email", contacted_on=today() - timedelta(days=10))
        fu = db.scalars(select(FollowUp).where(FollowUp.prospect_id == world["prospect"], FollowUp.kind == "follow_up_1")).one()
        fid = fu.id
        whatsapp = db.scalars(select(FollowUp).where(FollowUp.prospect_id == world["prospect"], FollowUp.kind == "follow_up_2")).one()
        followups.set_planned_channel(db, whatsapp.id, "whatsapp")
        wid = whatsapp.id
    out = ok(mcp, "draft_outreach_email", {"follow_up_id": fid}, ed)
    assert out["changed"] is True and out["follow_up_id"] == fid and out["state"] == "draft"
    assert ok(mcp, "draft_outreach_email", {"follow_up_id": fid}, ed)["changed"] is False
    assert "planned for WhatsApp, not email" in err(mcp, "draft_outreach_email", {"follow_up_id": wid}, ed)
    with session_scope() as db:
        assert db.scalar(select(func.count()).select_from(OutreachMessage).where(OutreachMessage.state != "draft")) == 0
        assert db.get(Prospect, world["prospect"]) is not None


def test_draft_without_address_is_refused(mcp: TestClient, fake: FakeZer0, world: dict[str, int]) -> None:  # noqa: ARG001
    with session_scope() as db:
        p = prospects.create_manual(db, name="No Mail", company="Quiet Co")
        cid = p.company_id
    assert "No e-mail address" in err(mcp, "draft_outreach_email", {"company_id": cid}, fake.mint(roles=["editor"]))
