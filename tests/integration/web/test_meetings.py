"""SMA-100: the company page's Meetings section - log a meeting held (when, what, how, who was there, notes, the pasted
transcript), see the history, edit and remove it. Logging never moves the company on a board; Metrics counts logged
meetings only (a meeting mentioned or proposed in a note is not a meeting held)."""

from __future__ import annotations

from datetime import timedelta
from html import unescape

from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.clock import utcnow
from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import Company, Meeting, MeetingPerson, Prospect
from sales0.services.activity import notes, outcomes
from sales0.services.crm import contacts, followup_log, lifecycle, prospects
from tests.integration.web.conftest import HX


def _company() -> tuple[int, int, int]:
    with session_scope() as db:
        p = prospects.create_manual(db, name="Priya Menon", company="Northwind Learning", email="priya@northwind.example")
        ravi, _ = contacts.upsert_row(db, full_name="Ravi Kumar", email="ravi@northwind.example", company_id=p.company_id)
        return p.company_id, p.id, ravi.id


def _when(days: int = 1) -> str:
    return (utcnow() - timedelta(days=days)).astimezone(get_settings().tz).strftime("%Y-%m-%dT%H:%M")


def test_log_see_edit_and_remove_a_meeting(client: TestClient) -> None:
    cid, pid, ravi = _company()
    before = client.get(f"/companies/{cid}").text
    assert 'id="company-meetings"' in before and 'id="meetings-empty"' in before
    with session_scope() as db:
        stage_before = (db.get(Company, cid).stage, db.get(Company, cid).sub_status)
    r = client.post(f"/companies/{cid}/meetings", headers=HX, data={
        "title": "Discovery call with L&D", "held_at": _when(), "kind": "video", "contact_ids": [str(ravi)],
        "notes": "They want two batches in January.", "transcript": "Ravi: we have 40 managers...\nUs: great."})
    assert r.status_code in (200, 204)
    page = unescape(client.get(f"/companies/{cid}").text)
    assert "Discovery call with L&D" in page and "Ravi Kumar" in page and "two batches in January" in page
    assert "we have 40 managers" in page and 'id="meetings-empty"' not in page
    with session_scope() as db:
        m = db.scalar(select(Meeting).where(Meeting.company_id == cid))
        mid = m.id
        assert db.scalar(select(MeetingPerson.contact_id).where(MeetingPerson.meeting_id == mid)) == ravi
        assert (db.get(Company, cid).stage, db.get(Company, cid).sub_status) == stage_before  # no board moved
    client.post(f"/companies/{cid}/meetings/{mid}", headers=HX, data={"title": "Discovery call (L&D + HR)", "held_at": _when(2),
                                                                       "kind": "in_person"})
    with session_scope() as db:
        m = db.get(Meeting, mid)
        assert (m.title, m.kind, m.transcript) == ("Discovery call (L&D + HR)", "in_person", None)
        assert db.scalar(select(MeetingPerson).where(MeetingPerson.meeting_id == mid)) is None
    client.post(f"/companies/{cid}/meetings/{mid}/delete", headers=HX)
    with session_scope() as db:
        assert db.get(Meeting, mid) is None


def test_a_meeting_needs_a_title_and_a_time_that_has_passed(client: TestClient) -> None:
    cid, _pid, _ravi = _company()
    j = {"Accept": "application/json"}
    assert client.post(f"/companies/{cid}/meetings", headers=j, data={"title": " ", "held_at": _when()}).status_code == 400
    assert client.post(f"/companies/{cid}/meetings", headers=j, data={"title": "Call", "held_at": ""}).status_code == 400
    future = (utcnow() + timedelta(days=2)).astimezone(get_settings().tz).strftime("%Y-%m-%dT%H:%M")
    assert client.post(f"/companies/{cid}/meetings", headers=j, data={"title": "Call", "held_at": future}).status_code == 400


def test_metrics_counts_logged_meetings_only(client: TestClient) -> None:
    cid, pid, _ravi = _company()
    with session_scope() as db:
        # a note that proposes a meeting, and one that says a call happened: neither is a logged meeting
        followup_log.add_note(db, None, pid, "Proposed a meeting next Tuesday", how="email")
        followup_log.add_note(db, None, pid, "Had a call with Priya, she is keen", how="call")
        notes.read_pending(db, llm=None)
        assert {t.key: t for t in outcomes.build(db).tiles}["outreach_meetings"].events == 0
    client.post(f"/companies/{cid}/meetings", headers=HX, data={"title": "Pricing discussion", "held_at": _when()})
    with session_scope() as db:
        o = outcomes.build(db)
        # SMA-269: Northwind was added by hand (a company we approached), so its meeting is prospect outreach
        assert {t.key: t for t in o.tiles}["outreach_meetings"].events == 1 and {t.key: t for t in o.tiles}["meetings"].events == 0
        assert [f.why for f in o.drill("outreach_meetings")] == ["Pricing discussion"]
        assert lifecycle.life_view(db, cid).stage == db.get(Company, cid).stage
        assert db.get(Prospect, pid).stage in ("new", "contacted")  # no board move from logging
