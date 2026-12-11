"""SMA-96: follow-ups are the one "do this later": assigned to a person (with whom, how, notes), optionally reviewed by
someone first (approve a message, gather information, give the go-ahead); once approved only the sent date is logged."""

from __future__ import annotations

from datetime import timedelta
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.clock import local_today
from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import FollowUp, Prospect, TeamMember
from sales0.services.crm import followups, prospects
from tests.integration.web.conftest import HX


def TODAY():  # noqa: N802
    return local_today(get_settings().tz)


@pytest.fixture
def team(client: TestClient) -> dict[str, int]:
    with session_scope() as db:
        people = {}
        for name in ("Sai", "Bhavya", "Gunjan"):
            m = TeamMember(name=name, email=f"{name.lower()}@team.example", role="admin" if name == "Sai" else "member")
            db.add(m)
            db.flush()
            people[name] = m.id
        p = prospects.create_manual(db, name="Assign Co")
        people["pid"] = p.id
        people["cid"] = db.get(Prospect, p.id).company_id
    client.post("/team/acting", data={"member_id": people["Sai"], "next": "/pipeline"})
    return people


def test_assign_a_follow_up_to_someone_else(client: TestClient, team: dict[str, int]) -> None:
    due = (TODAY() + timedelta(days=1)).isoformat()
    r = client.post(f"/pipeline/prospects/{team['pid']}/followups", headers=HX,
                    data={"assignee": str(team["Bhavya"]), "due_on": due, "channel": "linkedin", "note": "Send the case study"})
    assert "Follow-up assigned to Bhavya" in unescape(r.text)
    with session_scope() as db:
        f = db.scalar(select(FollowUp).where(FollowUp.prospect_id == team["pid"]))
        assert (f.assignee_member_id, f.created_by_member_id, f.planned_channel, f.note) == (
            team["Bhavya"], team["Sai"], "linkedin", "Send the case study")
        assert db.get(Prospect, team["pid"]).next_follow_up_on.isoformat() == due
        # Bhavya's due list has it once it is due; Gunjan's does not
        assert [v.id for v in followups.list_due(db, today=TODAY() + timedelta(days=1), member_id=team["Bhavya"]).due_today] == [f.id]
        assert followups.list_due(db, today=TODAY() + timedelta(days=1), member_id=team["Gunjan"]).due_today == []
        fid = f.id
    page = unescape(client.get(f"/companies/{team['cid']}").text)
    assert f'id="fu-{fid}"' in page and "Assigned to Bhavya" in page  # SMA-203: Next up row
    r = client.post(f"/pipeline/followups/{fid}/assign", headers=HX, data={"assignee": str(team["Gunjan"])})
    assert "assigned to Gunjan" in unescape(r.text)


def test_review_then_only_the_sent_date_is_logged(client: TestClient, team: dict[str, int]) -> None:
    r = client.post(f"/pipeline/prospects/{team['pid']}/followups", headers=HX, data={
        "assignee": str(team["Bhavya"]), "due_on": TODAY().isoformat(), "channel": "email", "note": "Pricing follow-up",
        "reviewer": str(team["Sai"]), "review_request": "Approve the pricing message before it goes"})
    assert "review asked of Sai" in unescape(r.text)
    with session_scope() as db:
        fid = db.scalar(select(FollowUp.id).where(FollowUp.prospect_id == team["pid"]))
        assert [v.id for v in followups.reviews_waiting(db, member_id=team["Sai"])] == [fid]
    inbox = unescape(client.get("/home").text)
    assert 'id="home-reviews"' in inbox and "Approve the pricing message" in inbox
    assert "Approve the pricing message" not in unescape(client.get("/pipeline").text)
    # it cannot be done while the review is pending
    r = client.post(f"/pipeline/followups/{fid}/done", headers={"Accept": "application/json"}, data={"channel": "email"})
    assert r.status_code == 409
    # sent back, then asked again, then approved with the message
    r = client.post(f"/pipeline/followups/{fid}/review", headers=HX, data={"decision": "changes", "note": "Mention the 10% discount"})
    assert "Sent back" in unescape(r.text)
    client.post(f"/pipeline/followups/{fid}/review-request", headers=HX,
                data={"reviewer": str(team["Sai"]), "review_request": "Updated with the discount"})
    r = client.post(f"/pipeline/followups/{fid}/review", headers=HX,
                    data={"decision": "approve", "note": "Hi Priya, as discussed: 10% off this quarter."})
    assert "only the sent date is left" in unescape(r.text)
    page = unescape(client.get(f"/companies/{team['cid']}").text)
    assert f'id="fu-{fid}"' in page and "Review from Sai: Hi Priya, as discussed: 10% off this quarter." in page  # SMA-203
    sent = (TODAY() - timedelta(days=1)).isoformat()
    r = client.post(f"/pipeline/followups/{fid}/done", headers=HX, data={"done_on": sent})
    assert "Follow-up done via Email" in unescape(r.text)
    with session_scope() as db:
        f = db.get(FollowUp, fid)
        assert f.done_at is not None and f.channel == "email" and f.note == "Hi Priya, as discussed: 10% off this quarter."
        assert f.done_at.astimezone(get_settings().tz).date().isoformat() == sent


def test_review_needs_what_to_review_and_an_active_member(client: TestClient, team: dict[str, int]) -> None:
    with session_scope() as db:
        fid = followups.add_custom(db, prospect_id=team["pid"], due_on=TODAY()).id
    r = client.post(f"/pipeline/followups/{fid}/review-request", headers={"Accept": "application/json"},
                    data={"reviewer": str(team["Sai"]), "review_request": " "})
    assert r.status_code == 400
    r = client.post(f"/pipeline/followups/{fid}/assign", headers={"Accept": "application/json"}, data={"assignee": "999999"})
    assert r.status_code == 400
