"""SMA-97: "Inbox" is now the page of what needs you today (reviews, your follow-ups due, enquiries to review,
insights); the old Inbox is "Enquiries" (same address); the pipeline's board is "Enquiry pipeline"."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from html import unescape

from fastapi.testclient import TestClient
from sqlalchemy import update

from sales0.clock import local_today
from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.db.models import Company, Prospect, TeamMember, TimelineEvent
from sales0.services import home
from sales0.services.crm import followups, prospects
from tests.integration.web.conftest import make_enquiry, triaged


def _today():  # type: ignore[no-untyped-def]
    return local_today(get_settings().tz)


def test_nav_renames_and_app_lands_on_the_inbox(client: TestClient) -> None:
    page = unescape(client.get("/inbox").text)
    assert '<a href="/home"' in page and ">Enquiries<" in page.replace("\n", "").replace("  ", "")
    assert "<h1>Enquiries</h1>" in page
    assert client.get("/app", follow_redirects=False).headers["location"] == "/home"
    assert "Enquiry pipeline" in client.get("/pipeline?tab=enquiries").text


def test_the_inbox_shows_reviews_followups_enquiries_and_insights(client: TestClient) -> None:
    with session_scope() as db:
        sai = TeamMember(name="Sai", email="sai@team.example", role="admin")
        bhavya = TeamMember(name="Bhavya", email="bhavya@team.example", role="member")
        db.add_all([sai, bhavya])
        db.flush()
        sai_id = sai.id
        p = prospects.create_manual(db, name="Quiet Co")
        pid = p.id
        cid = db.get(Prospect, pid).company_id
        db.execute(update(Company).where(Company.id == cid).values(stage="prospect", sub_status="contacted"))
        db.execute(update(Prospect).where(Prospect.id == pid).values(stage="contacted"))
        from sales0.services.crm.actor import Actor

        followups.add_custom(db, prospect_id=pid, due_on=_today() - timedelta(days=1), note="Chase the PO",
                             assignee_member_id=sai_id, actor=Actor("Bhavya", bhavya.id))
        f2 = followups.add_custom(db, prospect_id=pid, due_on=_today() + timedelta(days=3), note="Pricing",
                                  assignee_member_id=bhavya.id, actor=Actor("Bhavya", bhavya.id))
        followups.request_review(db, f2.id, sai_id, "Approve the pricing message")
        # everything about it happened 20 days ago: stuck
        db.execute(update(TimelineEvent).values(occurred_at=datetime.now(UTC) - timedelta(days=20)))
    make_enquiry("P1", **triaged("genuine", "Buyer", summary="GenAI workshop for 40 managers"))
    client.post("/team/acting", data={"member_id": sai_id, "next": "/home"})
    page = unescape(client.get("/home").text)
    assert 'id="home-reviews"' in page and "Approve the pricing message" in page
    assert 'id="home-followups"' in page and "Chase the PO" in page and "(overdue)" in page
    assert 'id="home-enquiries"' in page and "GenAI workshop for 40 managers" in page
    assert 'id="home-insights"' in page and "Quiet Co has been stuck" in page
    assert 'id="due-badge"' in page  # the nav badge counts the review + the overdue follow-up
    with session_scope() as db:
        assert home.attention_count(db, member=db.get(TeamMember, sai_id)) == 2


def test_an_empty_inbox_says_so(client: TestClient) -> None:
    page = unescape(client.get("/home").text)
    assert 'id="home-empty"' in page or 'id="home-insights"' in page
