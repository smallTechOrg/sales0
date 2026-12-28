"""SMA-69: the rebuilt Metrics page. Tiles in funnel order; each number opens the companies and people behind it.
The page also shows the funnel with time in stage, breakdowns flagged for small samples, closed reasons by category,
targets for enquiries / prospects / won only, and how much of the data has been read. It respects the offering filter."""

from __future__ import annotations

from html import unescape

from fastapi.testclient import TestClient
from sqlalchemy import select

from sales0.db.engine import session_scope
from sales0.db.models import Offering
from sales0.services.activity import notes, outcomes
from sales0.services.crm import followup_log, leads, prospects
from sales0.services.crm.actor import Actor
from tests.integration.web.conftest import HX, make_enquiry, triaged


def _seed() -> dict[str, int]:
    make_enquiry("P1", **triaged("genuine", "Buyer", summary="GenAI workshop for 40 managers"))
    sai = Actor("Sai", None)
    with session_scope() as db:
        a = prospects.create_manual(db, name="Northwind Learning")
        prospects.move_stage(db, a.id, "contacted", actor=sai)
        prospects.record_response(db, a.id, actor=sai)
        followup_log.add_note(db, None, a.id, "Had a call with Priya, she asked for pricing for 2 batches", how="call")
        leads.convert(db, a.id, actor=sai)
        b = prospects.create_manual(db, name="Kestrel Systems")
        prospects.close(db, b.id, "No response after 3 touches", actor=sai)
        notes.read_pending(db, llm=None)
        return {"a": a.id, "b": b.id}


def test_tiles_open_the_companies_behind_them(client: TestClient) -> None:
    _seed()
    page = unescape(client.get("/metrics/outcomes?period=4w").text)
    # SMA-274: one results table, then four tabs; the tiles, the funnel and "where to improve" are gone
    for gid in ("oc-topline", "oc-results-table", "oc-top-decks", "oc-tabs", "oc-targets", "oc-secondary", "oc-data"):
        assert f'id="{gid}"' in page, gid
    for gone in ("oc-outcomes", "oc-funnel", "oc-improve", "oc-who", "oc-tile-"):
        assert f'id="{gone}' not in page, gone
    for tab in ("Targets and activity", "Per person", "Sources and channels", "Closed reasons"):
        assert tab in page
    closed_tab = unescape(client.get("/metrics/outcomes?period=4w&tab=closed").text)
    assert 'id="oc-reasons"' in closed_tab and "Prospect outreach · 1 closed" in closed_tab and "No response" in closed_tab
    sources = unescape(client.get("/metrics/outcomes?period=4w&tab=sources&bk=Outreach+channel").text)
    assert 'id="oc-breakdown-table"' in sources and "<th scope=\"col\">Channel</th>" in sources
    # the numbers trace to named companies
    drill = unescape(client.get("/metrics/outcomes/drill/converted_lead", headers=HX).text)
    assert 'id="oc-drill-table"' in drill and "Northwind Learning" in drill and "Sai" in drill
    # SMA-269: Northwind was added by hand (a company we approached): its pricing question is outreach, not enquiries
    pricing = unescape(client.get("/metrics/outcomes/drill/outreach_pricing", headers=HX).text)
    assert "Northwind Learning" in pricing and "Pricing asked" in pricing
    assert "Northwind Learning" not in unescape(client.get("/metrics/outcomes/drill/pricing", headers=HX).text)
    closed = unescape(client.get("/metrics/outcomes/drill/outreach_closed").text)  # no JS: a page of its own
    assert "Kestrel Systems" in closed and "No response after 3 touches" in closed and "← Metrics" in closed
    assert client.get("/metrics/outcomes/drill/nope", headers={"Accept": "application/json"}).status_code == 404


def test_the_numbers_agree(client: TestClient) -> None:
    _seed()
    with session_scope() as db:
        o = outcomes.build(db)
        tiles = {t.key: t for t in o.tiles}
        assert tiles["converted_lead"].events == 1 and tiles["converted_lead"].companies == 1
        assert tiles["outreach_started"].events >= 1 and tiles["outreach_pricing"].events == 1 and tiles["pricing"].events == 0
        assert tiles["outreach_companies"].events >= 1  # SMA-269: companies contacted, next to people contacted
        assert tiles["meetings"].events == 0  # SMA-100: a call in a note is not a logged meeting
        assert tiles["outreach_closed"].events == 1
        assert [t.events for t in o.tiles] == [len(o.drill(t.key)) for t in o.tiles]
        stage = {s.key: s.count for s in o.funnel}
        assert stage["lead"] == 1 and stage["contacted"] >= 1
        assert {t.key for t in o.targets} == {"enquiries", "prospects", "won"}


def test_targets_and_the_offering_filter(client: TestClient) -> None:
    _seed()
    r = client.post("/metrics/outcomes/targets", data={"key": "won", "value": "1", "back": "/metrics/outcomes?period=4w"},
                    follow_redirects=False)
    assert r.status_code == 303
    page = unescape(client.get("/metrics/outcomes?period=4w").text)
    assert 'id="oc-target-won"' in page and "of 4 ·" in page
    assert client.post("/metrics/outcomes/targets", data={"key": "revenue", "value": "1"},
                       headers={"Accept": "application/json"}).status_code == 400
    with session_scope() as db:
        off = db.scalars(select(Offering).order_by(Offering.id)).first()
        oid, oname = off.id, off.name
    client.post("/offering-filter", data={"offering_id": str(oid), "next": "/metrics/outcomes"})
    page = unescape(client.get("/metrics/outcomes").text)
    assert 'id="oc-offering"' in page and oname in page
    drill = unescape(client.get("/metrics/outcomes/drill/converted_lead", headers=HX).text)
    assert "Northwind Learning" not in drill  # not a fit for that offering


def test_one_week_and_custom_date_ranges(client: TestClient) -> None:
    """SMA-144: a 1-week view against the 7 days before (weekly targets), and a custom range picked from the calendar."""
    from datetime import timedelta

    from sales0.clock import local_today
    from sales0.config import get_settings

    _seed()
    client.post("/metrics/outcomes/targets", data={"key": "enquiries", "value": "10"})
    page = unescape(client.get("/metrics/outcomes?period=1w").text)
    assert "(last 7 days)" in page  # SMA-209: with the dates
    assert 'id="oc-target-enquiries"' in page and "of 10 ·" in page  # one week's target
    assert '<option value="custom"' in page and 'id="oc-start"' in page and 'id="oc-end"' in page
    # SMA-274: complete Monday-to-Sunday weeks, the latest selected by default
    page = unescape(client.get("/metrics/outcomes").text)
    assert '<option value="wk0" selected>Week: ' in page and '<option value="wk1">Week: ' in page and "Showing the week of" in page
    assert unescape(client.get("/metrics/outcomes?period=wk1").text).count('<option value="wk1" selected>') == 1

    today = local_today(get_settings().tz)
    start, end = today - timedelta(days=2), today
    q = f"period=custom&start={start.isoformat()}&end={end.isoformat()}"
    page = unescape(client.get(f"/metrics/outcomes?{q}").text)
    assert "(3 days)</strong>" in page and 'id="oc-range-error"' not in page
    assert f'href="/metrics/outcomes/topline?{q}&pl=outreach&step=leads"' in page  # every number keeps the range
    assert "of 4 ·" in page  # 10 a week, scaled to 3 days
    drill = unescape(client.get(f"/metrics/outcomes/drill/converted_lead?{q}", headers=HX).text)
    assert "Northwind Learning" in drill
    # a range before anything happened shows nothing
    old = today - timedelta(days=400)
    empty = unescape(client.get(f"/metrics/outcomes/drill/converted_lead?period=custom&start={old}&end={old + timedelta(days=5)}",
                                headers=HX).text)
    assert "Northwind Learning" not in empty
    # bad ranges explain themselves and fall back to 4 weeks
    for bad in (f"start={end}&end={start}", f"start={start}&end={today + timedelta(days=1)}", "start=&end="):
        page = unescape(client.get(f"/metrics/outcomes?period=custom&{bad}").text)
        assert 'id="oc-range-error"' in page and "latest complete week" in page


def test_closed_list_shows_the_stage_each_company_is_at_now(client: TestClient) -> None:
    """SMA-224: a company closed in the period may have been reopened since: the Closed list says where it is now."""
    ids = _seed()
    closed = unescape(client.get("/metrics/outcomes/drill/outreach_closed", headers=HX).text)
    assert "Stage now" in closed and 'class="oc-stage-now">Closed' in closed
    with session_scope() as db:
        from sales0.db.models import Prospect
        from sales0.services.crm import lifecycle

        lifecycle.reopen(db, db.get(Prospect, ids["b"]).company_id, actor=Actor("Sai", None), is_admin=True)
    closed = unescape(client.get("/metrics/outcomes/drill/outreach_closed", headers=HX).text)
    assert "Kestrel Systems" in closed and 'class="oc-stage-now">Prospect' in closed
    assert "Stage now" not in unescape(client.get("/metrics/outcomes/drill/converted_lead", headers=HX).text)


def test_per_person_section_sma265(client: TestClient) -> None:
    from sales0.db.models import Prospect, TeamMember

    with session_scope() as db:
        ann = TeamMember(name="Ann Person", email="ann.person@example.test")
        bob = TeamMember(name="Bob Person", email="bob.person@example.test")
        db.add_all([ann, bob])
        db.flush()
        cid = db.get(Prospect, prospects.create_manual(db, name="Owned Co").id).company_id
        ids = ann.id, bob.id
    # the owner form records who assigned it (the signed-in account; none here = recorded with no actor)
    assert client.post(f"/companies/{cid}/owner", data={"owner_member_id": str(ids[1])}).status_code in (200, 303)
    with session_scope() as db:
        from sales0.services.crm import lifecycle

        lifecycle.set_owner(db, cid, ids[0], actor=Actor("Bob Person", ids[1]))
    page = unescape(client.get("/metrics/outcomes?period=4w&tab=people").text)
    assert 'id="oc-people"' in page and f'id="oc-person-{ids[0]}"' in page
    row = page.split(f'id="oc-person-{ids[0]}"')[1].split("</tr>")[0]
    assert "Ann Person" in row and "Bob Person 1" in row


def test_enquiry_and_outreach_are_counted_apart_sma269(client: TestClient) -> None:
    from sales0.db.models import Company, Prospect

    eid = make_enquiry("P9", **{**triaged("genuine", "Buyer", summary="Need a workshop"), "review_status": "accepted", "company": "Inbound Ltd"})
    with session_scope() as db:
        inbound = db.get(Prospect, prospects.ensure_for_enquiry(db, eid).id).company_id
        loose = Company(name="Loose Co", name_key="loose co")  # never in the pipeline, no enquiry: a company we approached
        db.add(loose)
        db.flush()
        ctx = outcomes._Ctx(db)  # noqa: SLF001
        assert ctx.outreach(None, loose.id) is True
        assert ctx.outreach(None, inbound) is False
        assert ctx.outreach(None, None) is False  # an enquiry with no company stays an enquiry
    page = unescape(client.get("/metrics/outcomes?period=4w").text)
    assert 'id="oc-row-enquiry"' in page and 'id="oc-row-outreach"' in page  # SMA-274: the two pipelines, one row each
    # the per-person results, with its channel filter and a response-rate bar
    page = unescape(client.get("/metrics/outcomes?period=4w&tab=people").text)
    assert 'id="oc-results"' in page and 'name="pr_channel"' in page and 'id="oc-results-totals"' in page
    assert client.get("/metrics/outcomes?pr_channel=linkedin").status_code == 200
    assert client.get("/metrics/outcomes?pr_channel=bogus").status_code == 200


def test_results_table_filters_and_clicked_companies_sma274(client: TestClient) -> None:
    from sales0.db.models import Company, Lead, Prospect, TeamMember
    from sales0.services.activity import topline

    ids = _seed()
    with session_scope() as db:
        bo = TeamMember(name="Bhavya", email="bhavya@top.test")
        db.add(bo)
        db.flush()
        north = db.get(Prospect, ids["a"]).company_id
        db.get(Company, north).owner_member_id = bo.id
        bo_id = north and bo.id
        o = outcomes.build(db)
        enq = topline.build(db, o.facts, pipeline="enquiry")
        assert enq.first_label == "Enquiries added" and enq.counts[0] >= 1 and enq.counts[1:] == [0, 0, 0, 0]
        out = topline.build(db, o.facts, pipeline="outreach")
        # Northwind: contacted, replied, asked for pricing (meaningful engagement), became a lead - counted at each step once
        assert out.first_label == "Companies contacted" and out.counts == [1, 1, 1, 1, 0] and out.lost == 0
        assert [s.pct_prev for s in out.steps][1:4] == [100, 100, 100]
        assert dict((k, n) for k, _label, n in out.drops) == {"d0": 0, "d1": 0, "d2": 0, "d3": 1}
        (row,) = out.rows
        assert row.company == "Northwind Learning" and row.owner == "Bhavya" and row.progress == "Lead" and row.stage.startswith("Lead")
        assert out.groups("owner") == [("Bhavya", [1, 1, 1, 1, 0])]
        assert topline.build(db, o.facts, pipeline="outreach", owner_id=bo_id).counts[0] == 1
        assert topline.build(db, o.facts, pipeline="outreach", owner_id=bo_id + 999).counts[0] == 0
        for lead in db.query(Lead).all():
            lead.stage, lead.closed_at = "lost", lead.opened_at
    page = unescape(client.get(f"/metrics/outcomes?period=4w&owner={bo_id}&by=owner").text)
    assert 'id="oc-results-table"' in page and "Prospect outreach" in page and "Enquiry sourcing" in page
    for col in ("Added / contacted", "Responded", "Engaged", "Leads", "Won", "Lost"):
        assert col in page
    assert 'name="pl"' not in page and 'name="owner"' in page and f'<option value="{bo_id}" selected>Bhavya</option>' in page
    assert "Bhavya's companies" in page and '<tr class="oc-sub"><th scope="row">Bhavya</th>' in page  # By owner rows
    assert "oc-who-table" not in page and "oc-drops" not in page
    q = f"period=4w&pl=outreach&owner={bo_id}"
    drill = unescape(client.get(f"/metrics/outcomes/topline?{q}&step=leads", headers=HX).text)
    assert 'id="oc-top-table"' in drill and "Northwind Learning" in drill and "Current stage" in drill and "Leads · Prospect outreach · 1" in drill
    for col in ("Company and contact", "Owner", "Progress", "Last change", "Why"):
        assert col in drill
    assert "lost" in drill and "Bhavya" in drill  # the owner, and the lead lost since
    lost = unescape(client.get(f"/metrics/outcomes/topline?{q}&step=lost", headers=HX).text)
    assert "Lost · Prospect outreach · 1" in lost and "Northwind Learning" in lost
    none = unescape(client.get(f"/metrics/outcomes/topline?{q}&step=leads&stage=Nowhere", headers=HX).text)
    assert "0 of 1 company" in none and "No companies here." in none
    sorted_ = unescape(client.get(f"/metrics/outcomes/topline?{q}&step=added&sort=company&desc=1", headers=HX).text)
    assert 'aria-sort="descending"' in sorted_
    by = unescape(client.get(f"/metrics/outcomes/topline?{q}&step=responded&by=owner&val=Bhavya", headers=HX).text)
    assert "Responded · Prospect outreach · Bhavya · 1" in by
    decks = unescape(client.get(f"/metrics/outcomes/topline?{q}&step=decks", headers=HX).text)
    assert "Profiles and proposals · 0" in decks and "owner filter doesn't apply" in decks
    plain = client.get(f"/metrics/outcomes/topline?{q}&step=won")
    assert plain.status_code == 200 and "← Metrics" in plain.text  # no JavaScript: a page of its own
    assert client.get("/metrics/outcomes/topline?step=nope", headers={"Accept": "application/json"}).status_code == 404
    assert client.get("/metrics/outcomes?by=offering").status_code == 200
    for tab in ("targets", "people", "sources", "closed", "bogus"):
        assert client.get(f"/metrics/outcomes?tab={tab}&owner={bo_id}&by=offering").status_code == 200
