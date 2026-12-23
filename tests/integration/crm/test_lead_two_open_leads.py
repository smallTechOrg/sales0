"""SMA-236: a company with two open leads (one per merged prospect) shows the furthest along. Moving it from Qualified
to On hold must move it: before, only the newest lead moved (already On hold), so the card stayed in Qualified."""

from __future__ import annotations

from sales0.db.engine import session_scope
from sales0.db.models import Company, Lead, Prospect
from sales0.services.crm import company_pipeline, leads, lifecycle, prospects


def _board(db) -> dict[str, list[int]]:  # type: ignore[no-untyped-def]
    return {col.key: [c.id for c in col.cards] for col in company_pipeline.tab_board(db, "leads").columns}


def test_two_open_leads_move_together(db_url: str) -> None:
    with session_scope() as db:
        first = db.get(Prospect, prospects.create_manual(db, name="Adtriox (Syed)").id)
        cid = first.company_id
        second = Prospect(name="Adtriox", company_id=cid, source="manual", status="open")
        db.add(second)
        db.flush()
        leads.convert(db, first.id, stage="qualified", require_contact=False)
        leads.convert(db, second.id, stage="on_hold", require_contact=False)
        lifecycle._refresh(db, db.get(Company, cid))  # noqa: SLF001
    with session_scope() as db:
        assert db.get(Company, cid).sub_status == "qualified" and cid in _board(db)["qualified"]
        lifecycle.move_to(db, cid, "lead:on_hold")
    with session_scope() as db:
        assert db.get(Company, cid).sub_status == "on_hold"
        assert cid in _board(db)["on_hold"] and cid not in _board(db)["qualified"]
        assert {ld.stage for ld in db.query(Lead).filter(Lead.closed_at.is_(None))} == {"on_hold"}
        lifecycle.move_to(db, cid, "lead:engaged")  # and back out again
    with session_scope() as db:
        assert db.get(Company, cid).sub_status == "engaged"
