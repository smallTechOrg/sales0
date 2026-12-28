"""SMA-145: the secondary (activity) metrics, weekly and apart from the main results, against weekly targets.
SMA-138: the enquiry pipeline has no Qualified / Engaged / Won columns (the Leads board keeps its own).
SMA-125: links that leave sales0 are marked, LinkedIn links carry the LinkedIn mark (one stylesheet rule)."""

from __future__ import annotations

from datetime import date
from html import unescape

from fastapi.testclient import TestClient

from sales0.db.engine import session_scope
from sales0.services.activity import notes, secondary
from sales0.db.models import Prospect
from sales0.services.crm import followup_log, prospects
from sales0.services.crm.actor import Actor
from sales0.web.templating import STATIC_DIR
from tests.integration.web.conftest import make_enquiry, triaged


def test_secondary_metrics_are_weekly_with_targets(client: TestClient) -> None:
    with session_scope() as db:
        sai = Actor("Sai", None)
        a = prospects.create_manual(db, name="Northwind Learning")
        prospects.move_stage(db, a.id, "contacted", actor=sai)
        prospects.move_stage(db, a.id, "follow_up", actor=sai)
        b = prospects.create_manual(db, name="Acme Enquiry")  # SMA-210: "Enquiries contacted" counts enquiry companies only
        db.get(Prospect, b.id).source = "enquiry"
        prospects.move_stage(db, b.id, "contacted", actor=sai)
        followup_log.add_note(db, None, a.id, "Pinged them on WhatsApp about the workshop", how="whatsapp")
        followup_log.add_note(db, None, a.id, "Called Priya, she asked for pricing", how="call")
        notes.read_pending(db, llm=None)
        s = secondary.build(db)
        rows = {r.key: r for r in s.rows}
        assert len(s.weeks) == 4 and [d.key for d in secondary.DEFS] == [r.key for r in s.rows]
        assert rows["first_contact"].this_week == 1 and rows["prospects_found"].this_week == 1
        # SMA-269: Northwind is a company we approached: its follow-up, WhatsApp, call and pricing are prospect outreach,
        # never in the enquiry rows
        assert rows["first_follow_up"].this_week == rows["whatsapp_sent"].this_week == rows["calls_made"].this_week == 0
        assert rows["meeting_or_pricing"].this_week == 0
        assert rows["out_follow_up"].this_week == 1 and rows["out_whatsapp"].this_week == 1 and rows["out_calls"].this_week == 1
        assert rows["out_meeting_or_pricing"].this_week == 1
        assert rows["out_companies"].this_week == 1 and rows["out_people"].this_week >= 1
        assert rows["enq_linkedin_scraping"].target == 15 and rows["calls_made"].target is None
        assert rows["first_contact"].pct == 4  # 1 of 25
    page = unescape(client.get("/metrics/outcomes").text)  # SMA-274: the first tab, complete weeks as bars
    assert 'id="oc-secondary"' in page and "Weekly activity" in page and 'class="oc-cols"' in page and "data-tip=" in page
    for label in ("LinkedIn scraping", "WhatsApp messages sent", "People being tracked", "Contacts from prospects found",
                  "Connections who said yes"):
        assert label in page
    client.post("/metrics/outcomes/secondary-targets", data={"key": "calls_made", "value": "10"})
    with session_scope() as db:
        assert secondary.targets(db)["calls_made"] == 10
    assert client.post("/metrics/outcomes/secondary-targets", data={"key": "nope", "value": "1"},
                       headers={"Accept": "application/json"}).status_code == 400
    assert client.get("/metrics/outcomes?sw=8").status_code == 200


def test_the_enquiry_pipeline_has_no_qualified_engaged_or_won_column(client: TestClient) -> None:
    eid = make_enquiry("P1", **triaged("genuine", "Buyer", company="Acme"))
    client.post("/inbox/decide", data={"enquiry_ids": str(eid), "decision": "accept"})
    board = unescape(client.get("/pipeline?tab=enquiries").text)
    assert 'id="enquiry-board"' in board
    for key in ("qualified", "engaged", "won"):
        assert f'id="ecol-{key}"' not in board and f'<option value="{key}"' not in board.split('id="enquiry-board"', 1)[1]
    assert 'id="ecol-contacted"' in board
    leads = client.get("/pipeline?tab=leads").text  # the Leads board keeps its stages
    assert "Qualified" in leads and "Engaged" in leads


def test_external_and_linkedin_links_are_marked() -> None:
    css = (STATIC_DIR / "css" / "app.css").read_text(encoding="utf-8")
    assert 'a[href^="https://"]:not(.btn)::after' in css and 'a[href*="linkedin.com/"]:not(.btn)::before' in css
    assert date.today()  # noqa: S101 - keeps the import used when the stylesheet moves
