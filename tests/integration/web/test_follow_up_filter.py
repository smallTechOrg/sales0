"""SMA-285: the Follow-up filter (All / Follow-up set / No follow-up set) on the Enquiries and Prospects pipelines:
"set" = an open follow-up (overdue counts; done or cancelled ones do not), in board and list view, with other filters."""

from __future__ import annotations

from datetime import UTC, date, datetime

from fastapi.testclient import TestClient
from sqlalchemy import update

from sales0.db.engine import session_scope
from sales0.db.models import FollowUp, Prospect
from sales0.services.crm import company_pipeline, prospects
from tests.integration.web.conftest import make_enquiry, triaged


def _fu(db, pid: int, due: date, *, done: bool = False) -> None:  # type: ignore[no-untyped-def]
    db.add(FollowUp(prospect_id=pid, kind="custom", due_on=due, done_at=datetime(2026, 12, 1, tzinfo=UTC) if done else None))
    db.flush()


def _seed() -> dict[str, int]:
    eid_set = make_enquiry("P1", **{**triaged("genuine", "Buyer", summary="Need a workshop"), "review_status": "accepted", "company": "Inbound Set"})
    eid_none = make_enquiry("P2", **{**triaged("genuine", "Buyer", summary="Need training"), "review_status": "accepted", "company": "Inbound None"})
    with session_scope() as db:
        ids = {
            "in_set": prospects.ensure_for_enquiry(db, eid_set).id, "in_none": prospects.ensure_for_enquiry(db, eid_none).id,
            "out_set": prospects.create_manual(db, name="Cold Set").id, "out_overdue": prospects.create_manual(db, name="Cold Overdue").id,
            "out_none": prospects.create_manual(db, name="Cold None").id,
        }
        db.execute(update(FollowUp).values(cancelled_at=datetime(2026, 12, 1, tzinfo=UTC)))  # start from none
        _fu(db, ids["in_set"], date(2027, 1, 10))
        _fu(db, ids["out_set"], date(2027, 1, 10))
        _fu(db, ids["out_overdue"], date(2026, 1, 10))  # overdue still counts as set
        _fu(db, ids["out_none"], date(2027, 1, 10), done=True)  # done: not set
        return {k: db.get(Prospect, v).company_id for k, v in ids.items()}


def test_filter_on_boards_and_list(db_url: str) -> None:
    co = _seed()
    with session_scope() as db:
        def prospects_board(fu):  # type: ignore[no-untyped-def]
            return {c.id for col in company_pipeline.tab_board(db, "prospects", follow_up=fu).columns for c in col.cards}

        def enquiries(fu):  # type: ignore[no-untyped-def]
            return {c.company_id for col in company_pipeline.enquiry_board(db, follow_up=fu).columns for c in col.cards}

        assert prospects_board("set") == {co["out_set"], co["out_overdue"]}
        assert prospects_board("none") == {co["out_none"]}
        assert prospects_board(None) == {co["out_set"], co["out_overdue"], co["out_none"]}
        listed = {c.id for c in company_pipeline.company_list(db, stage="prospect", follow_up="none").items}
        assert listed == {co["out_none"]}
        assert enquiries("set") == {co["in_set"]} and enquiries("none") == {co["in_none"]}
        with_search = company_pipeline.tab_board(db, "prospects", follow_up="set", q="overdue")
        assert {c.id for col in with_search.columns for c in col.cards} == {co["out_overdue"]}  # together with the search


def test_filter_on_the_pipeline_page(db_url: str, client: TestClient) -> None:
    co = _seed()
    page = client.get("/pipeline?tab=prospects&fu=set").text
    assert 'id="f-fu"' in page and '<option value="set" selected>' in page
    assert f'id="company-{co["out_set"]}"' in page and f'id="company-{co["out_none"]}"' not in page
    lst = client.get("/pipeline?tab=prospects&layout=list&fu=none").text
    assert f'/companies/{co["out_none"]}' in lst and f'/companies/{co["out_set"]}"' not in lst
    enq = client.get("/pipeline?tab=enquiries&fu=none").text
    assert 'id="f-fu"' in enq and "Inbound None" in enq and "Inbound Set" not in enq
    assert 'id="f-fu"' not in client.get("/pipeline?tab=leads").text  # Enquiries and Prospects only
