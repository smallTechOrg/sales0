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
    page = unescape(client.get("/metrics/outcomes").text)
    for gid in ("oc-outcomes", "oc-funnel", "oc-breakdowns", "oc-reasons", "oc-targets", "oc-data"):
        assert f'id="{gid}"' in page, gid
    assert 'id="oc-tile-enquiries_added"' in page and 'id="oc-tile-converted_lead"' in page
    assert 'href="/metrics/outcomes/drill/pricing?period=4w"' in page
    # the numbers trace to named companies
    drill = unescape(client.get("/metrics/outcomes/drill/converted_lead", headers=HX).text)
    assert 'id="oc-drill-table"' in drill and "Northwind Learning" in drill and "Sai" in drill
    pricing = unescape(client.get("/metrics/outcomes/drill/pricing", headers=HX).text)
    assert "Northwind Learning" in pricing and "Pricing asked" in pricing
    closed = unescape(client.get("/metrics/outcomes/drill/outreach_closed").text)  # no JS: a page of its own
    assert "Kestrel Systems" in closed and "No response after 3 touches" in closed and "← Metrics" in closed
    assert "No response" in page  # the closed reason category
    assert client.get("/metrics/outcomes/drill/nope", headers={"Accept": "application/json"}).status_code == 404


def test_the_numbers_agree(client: TestClient) -> None:
    _seed()
    with session_scope() as db:
        o = outcomes.build(db)
        tiles = {t.key: t for t in o.tiles}
        assert tiles["converted_lead"].events == 1 and tiles["converted_lead"].companies == 1
        assert tiles["outreach_started"].events >= 1 and tiles["pricing"].events == 1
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
    page = unescape(client.get("/metrics/outcomes").text)
    assert 'id="oc-target-won"' in page and "of 4 (" in page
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
