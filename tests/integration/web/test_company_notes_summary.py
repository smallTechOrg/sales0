"""SMA-205: a Notes section of its own (newest first, who and when; old notes carried over; the timeline keeps the
activity). SMA-207: the header's one-line summary shows medium, stage, last contacted and the next follow-up."""

from __future__ import annotations

from datetime import timedelta
from html import unescape

from fastapi.testclient import TestClient
from sqlalchemy import func, select

from sales0.clock import local_today, utcnow
from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import FollowUp, Prospect, TeamMember, TimelineEvent
from sales0.services.crm import contacts, followup_flow, prospects, timeline
from sales0.services.crm.actor import Actor
from tests.integration.web.conftest import HX


def _setup(client: TestClient) -> dict[str, int]:
    with session_scope() as db:
        m = TeamMember(name="Sai", email="sai@team.example", role="admin")
        db.add(m)
        db.flush()
        p = prospects.create_manual(db, name="Northwind Learning", company="Northwind Learning")
        cid = db.get(Prospect, p.id).company_id
        arjun, _ = contacts.upsert_row(db, full_name="Arjun Mehta", email="arjun@northwind.example", company_id=cid)
        contacts.link(db, arjun.id, "prospect", p.id)
        ids = {"sai": m.id, "pid": p.id, "cid": cid, "arjun": arjun.id}
    client.post("/team/acting", data={"member_id": ids["sai"], "next": "/home"})
    return ids


def _section(page: str, sid: str) -> str:
    return page.split(f'id="{sid}"', 1)[1].split("</section>", 1)[0]


def test_notes_have_their_own_section_and_old_notes_are_carried_over(client: TestClient) -> None:
    ids = _setup(client)
    with session_scope() as db:  # written before SMA-205: a plain note row, and an app "note" (an edit)
        db.add(TimelineEvent(subject_type="prospect", subject_id=ids["pid"], company_id=ids["cid"], kind="note", body="Old note: CFO is keen",
                             actor="Gunjan", occurred_at=utcnow() - timedelta(days=3)))
        db.add(TimelineEvent(subject_type="company", subject_id=ids["cid"], company_id=ids["cid"], kind="note", body="Details edited: city",
                             actor="Sai", occurred_at=utcnow() - timedelta(days=2)))
        timeline.add_event(db, subject_type="prospect", subject_id=ids["pid"], kind="note", body="Moved to Contacted: x", actor=Actor("Sai"),
                           data={"system": True})
    r = client.post(f"/pipeline/prospects/{ids['pid']}/note", headers=HX, data={"body": "Arjun wants a demo next week"})
    assert r.status_code == 200 and 'hx-swap-oob="outerHTML:#company-notes"' in r.text
    page = unescape(client.get(f"/companies/{ids['cid']}").text)
    notes = _section(page, "company-notes")
    assert 'id="note-form"' in notes and "Arjun wants a demo next week" in notes and "Old note: CFO is keen" in notes
    assert notes.index("Arjun wants a demo next week") < notes.index("Old note: CFO is keen")  # newest first
    assert "Sai" in notes and "Gunjan" in notes and "Details edited" not in notes and "Moved to Contacted" not in notes
    tl = _section(page, "timeline-card")
    assert "Details edited: city" in tl and "Arjun wants a demo" not in tl and "Old note: CFO is keen" not in tl


def test_summary_line_shows_medium_stage_last_contacted_and_next_follow_up(client: TestClient) -> None:
    ids = _setup(client)
    page = unescape(client.get(f"/companies/{ids['cid']}").text)
    line = page.split('id="company-summary-line"', 1)[1].split("</p>", 1)[0]
    assert "Medium</span> —" in line and "Last contacted</span> not yet" in line and "Next follow-up</span> none" in line
    today = local_today(get_settings().tz)
    nxt = followup_flow.working_days_ahead(today)
    client.post(f"/followups/prospect/{ids['pid']}/new", headers=HX, data={
        "note": "Messaged Arjun", "contact": str(ids["arjun"]), "happened_on": (today - timedelta(days=1)).isoformat(),
        "mediums": ["linkedin", "email"], "next_on": "1", "next_text": "Send pricing", "next_when": nxt.isoformat(), "for_member": str(ids["sai"])})
    page = unescape(client.get(f"/companies/{ids['cid']}").text)
    line = page.split('id="company-summary-line"', 1)[1].split("</p>", 1)[0]
    assert "Medium</span> LinkedIn, Email" in line and "Stage</span> Prospect" in line
    assert f"Last contacted</span> {(today - timedelta(days=1)).strftime('%d %b %Y')}" in line
    with session_scope() as db:  # the earliest open follow-up (the first contact also schedules Follow-up 1)
        first = db.scalar(select(func.min(FollowUp.due_on)).where(FollowUp.prospect_id == ids["pid"], FollowUp.done_at.is_(None),
                                                                 FollowUp.cancelled_at.is_(None)))
    assert first is not None and first <= nxt
    assert f"Next follow-up</span> <span class=\"\">{first.strftime('%d %b %Y')}</span> · " in line
