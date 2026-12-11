"""SMA-203: the follow-up section - + New follow-up (What happened and/or Next follow-up, one Save), Next up (Overdue /
Today / Later; Done with a note; Review = one click, the reviewer sends it back with notes; ⋯ assign / move / remove)
and History (newest first, mediums, who logged it, the task it finished)."""

from __future__ import annotations

from datetime import timedelta
from html import unescape

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.clock import local_today
from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import FollowUp, FollowUpNote, Prospect, TeamMember
from sales0.services.activity import notes
from sales0.services.crm import contacts, followup_flow, prospects
from tests.integration.web.conftest import HX

J = {"Accept": "application/json"}


def _today():  # type: ignore[no-untyped-def]
    return local_today(get_settings().tz)


@pytest.fixture
def team(client: TestClient) -> dict[str, int]:
    with session_scope() as db:
        ids = {}
        for name in ("Sai", "Gunjan"):
            m = TeamMember(name=name, email=f"{name.lower()}@team.example", role="admin" if name == "Sai" else "member")
            db.add(m)
            db.flush()
            ids[name] = m.id
        p = prospects.create_manual(db, name="Northwind Learning", company="Northwind Learning")
        ids["pid"], ids["cid"] = p.id, db.get(Prospect, p.id).company_id
        arjun, _ = contacts.upsert_row(db, full_name="Arjun Mehta", email="arjun@northwind.example", company_id=ids["cid"])
        contacts.link(db, arjun.id, "prospect", p.id)
        ids["arjun"] = arjun.id
    client.post("/team/acting", data={"member_id": ids["Sai"], "next": "/home"})
    return ids


def _new(client: TestClient, team: dict[str, int], **data: object):  # type: ignore[no-untyped-def]
    return client.post(f"/followups/prospect/{team['pid']}/new", headers=HX, data=data)


def test_new_follow_up_logs_and_plans_with_one_save(client: TestClient, team: dict[str, int]) -> None:
    page = unescape(client.get(f"/companies/{team['cid']}").text)
    assert 'id="fs-new"' in page and "+ New follow-up" in page and 'id="fs-next-up"' in page and 'id="fs-history"' in page
    nxt = followup_flow.working_days_ahead(_today())
    r = _new(client, team, note="Spoke to Arjun on a call. Needs approval first.", contact=str(team["arjun"]),
             happened_on=_today().isoformat(), mediums=["call", "other"], other="Zoom", next_on="1", next_text="Send pricing",
             next_when=nxt.isoformat(), for_member=str(team["Gunjan"]), reviewer=str(team["Sai"]))
    assert r.status_code == 200 and 'hx-swap-oob="outerHTML:#follow-ups"' in r.text and "Saved:" in unescape(r.text)
    with session_scope() as db:
        log = db.scalar(select(FollowUpNote).where(FollowUpNote.prospect_id == team["pid"]))
        assert (log.mediums, log.other_medium, log.contact_id, log.how) == ("call,other", "Zoom", team["arjun"], "call")
        f = db.scalar(select(FollowUp).where(FollowUp.prospect_id == team["pid"], FollowUp.note == "Send pricing"))
        assert (f.note, f.due_on, f.assignee_member_id, f.contact_id) == ("Send pricing", nxt, team["Gunjan"], team["arjun"])
        assert (f.review_status, f.reviewer_member_id) == ("requested", team["Sai"])  # goes to the reviewer first
        assert log.follow_up_id == f.id
    page = unescape(client.get(f"/companies/{team['cid']}").text)
    assert "Send pricing" in page and "Sai to review · from Gunjan" in page and "Add review" in page  # Sai is the reviewer
    assert "Other (Zoom)" in page and "Spoke to Arjun on a call" in page


def test_each_part_must_be_complete(client: TestClient, team: dict[str, int]) -> None:
    def err(**data: object) -> str:
        r = client.post(f"/followups/prospect/{team['pid']}/new", headers=J, data=data)
        assert r.status_code == 400
        return r.json()["error"]["message"]

    assert "Fill in what happened" in err()
    assert "Pick the person" in err(note="Called", happened_on=_today().isoformat(), mediums=["call"])
    assert "medium" in err(note="Called", contact="nobody", happened_on=_today().isoformat())
    assert "future" in err(note="Called", contact="nobody", mediums=["call"], happened_on=(_today() + timedelta(days=1)).isoformat())
    assert "what to do next" in err(next_on="1", next_when=_today().isoformat(), for_member=str(team["Sai"]))
    # a next follow-up alone is fine, linked to the person under With
    r = client.post(f"/followups/prospect/{team['pid']}/new", headers=J,
                    data={"next_on": "1", "next_text": "Call back", "next_when": "pick", "next_date": _today().isoformat(),
                          "for_member": str(team["Sai"]), "contact": str(team["arjun"])})
    assert r.status_code == 200


def _planned(team: dict[str, int], owner: str = "Sai", when=None) -> int:  # type: ignore[no-untyped-def]
    with session_scope() as db:
        _log, f = followup_flow.save_new(db, followup_flow.Target(team["pid"]), plan_next=True, next_text="Send the deck",
                                         next_on=when or _today(), for_member=team[owner], contact=str(team["arjun"]))
        return f.id  # type: ignore[union-attr]


def test_done_needs_a_note_and_moves_the_log_to_history(client: TestClient, team: dict[str, int]) -> None:
    fid = _planned(team)
    r = client.post(f"/followups/{fid}/complete", headers=J, data={"note": " ", "contact": str(team["arjun"]), "mediums": ["email"]})
    assert r.status_code == 400 and "note" in r.json()["error"]["message"]
    nxt = (_today() + timedelta(days=5)).isoformat()
    r = client.post(f"/followups/{fid}/complete", headers=HX, data={
        "note": "Sent the deck by email.", "contact": str(team["arjun"]), "mediums": ["email"],
        "next_on": "1", "next_text": "Check they read it", "next_date": nxt, "for_member": str(team["Gunjan"])})
    assert r.status_code == 200 and "Marked done; next follow-up" in unescape(r.text)
    with session_scope() as db:
        f = db.get(FollowUp, fid)
        assert f.done_at is not None and f.channel == "email"
        log = db.scalar(select(FollowUpNote).where(FollowUpNote.done_follow_up_id == fid))
        assert log is not None and log.notes == "Sent the deck by email."
    page = unescape(client.get(f"/companies/{team['cid']}").text)
    assert "Finished task: Send the deck" in page and "Check they read it" in page


def test_review_goes_to_the_reviewer_and_comes_back_with_notes(client: TestClient, team: dict[str, int]) -> None:
    fid = _planned(team, owner="Gunjan", when=_today() + timedelta(days=3))
    r = client.post(f"/followups/{fid}/send-review", headers=HX, data={"reviewer": str(team["Sai"])})
    assert "Sent to Sai for review." in unescape(r.text)
    assert client.post(f"/followups/{fid}/complete", headers=J,
                       data={"note": "x", "contact": "nobody", "mediums": ["email"]}).status_code == 409  # not while in review
    # only the reviewer can add the review
    client.post("/team/acting", data={"member_id": team["Gunjan"], "next": "/home"})
    assert client.post(f"/followups/{fid}/add-review", headers=J, data={"notes": "ok"}).status_code == 403
    assert "Add review" not in unescape(client.get(f"/companies/{team['cid']}").text)
    client.post("/team/acting", data={"member_id": team["Sai"], "next": "/home"})
    assert client.post(f"/followups/{fid}/add-review", headers=J, data={"notes": " "}).status_code == 400
    r = client.post(f"/followups/{fid}/add-review", headers=HX, data={"notes": "Mention the 10% discount."})
    assert "Review sent back to Gunjan." in unescape(r.text)
    with session_scope() as db:
        f = db.get(FollowUp, fid)
        assert (f.review_status, f.review_note, f.due_on) == ("approved", "Mention the 10% discount.", _today() + timedelta(days=3))
        assert db.scalar(select(FollowUpNote.how).where(FollowUpNote.prospect_id == team["pid"])) == "review"
    page = unescape(client.get(f"/companies/{team['cid']}").text)
    assert "Review from Sai: Mention the 10% discount." in page


def test_assign_move_and_remove(client: TestClient, team: dict[str, int]) -> None:
    fid = _planned(team)
    later = _today() + timedelta(days=9)
    client.post(f"/followups/{fid}/edit", headers=HX, data={"assignee": str(team["Gunjan"]), "due_on": later.isoformat()})
    with session_scope() as db:
        f = db.get(FollowUp, fid)
        assert (f.assignee_member_id, f.due_on) == (team["Gunjan"], later)
    page = unescape(client.get(f"/companies/{team['cid']}").text)
    assert 'id="fs-group-later"' in page and "Assigned to Gunjan" in page
    client.post(f"/followups/{fid}/remove", headers=HX)
    with session_scope() as db:
        assert db.get(FollowUp, fid).cancelled_at is not None


def test_analytics_count_every_medium(client: TestClient, team: dict[str, int]) -> None:
    _new(client, team, note="Pinged on LinkedIn and email", contact=str(team["arjun"]), happened_on=_today().isoformat(),
         mediums=["linkedin", "email", "other"], other="SMS")
    with session_scope() as db:
        notes.read_pending(db, llm=None)
        from sales0.db.models import ActivityEvent

        channels = {c for (c,) in db.execute(select(ActivityEvent.channel).where(ActivityEvent.event_type == "follow_up"))}
        assert {"linkedin", "email", "other"} <= channels
