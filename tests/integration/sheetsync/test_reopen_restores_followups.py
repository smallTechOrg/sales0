"""SMA-166: a sheet sync that sets a closed prospect back to open restores the follow-ups that close cancelled."""

from __future__ import annotations

from datetime import date, timedelta

from sqlalchemy import select

from sales0.db.engine import session_scope
from sales0.db.models.crm import FollowUp, Prospect
from sales0.db.models.timeline import TimelineEvent
from sales0.services.crm import followups, prospects
from tests.integration.sheetsync.conftest import NOW
from tests.unit.sheetsync import fixtures as fx

PROSPECTS = fx.TABS[3]
T0, T1, T2 = NOW + timedelta(days=1), NOW + timedelta(days=2), NOW + timedelta(days=3)


def _person(status: str) -> dict[str, str]:
    return {"Prospects": fx.to_csv([fx.PERSON_HEADER, ["Asha Test", "https://www.linkedin.com/in/asha-r166", "Co", "", status, "", "", ""]])}


def test_a_sheet_reopen_restores_the_followups_the_close_cancelled(sync) -> None:  # type: ignore[no-untyped-def]
    sync(_person("Message sent"), tabs=(PROSPECTS,))
    with session_scope() as db:
        p = db.scalar(select(Prospect).where(Prospect.sheet_status == "Message sent"))
        assert p is not None and p.status == "open" and p.stage_source == "sheet"
        pid = p.id
        early = followups.add_custom(db, prospect_id=pid, due_on=date(2026, 11, 2), now=T0)
        followups.cancel_open(db, prospect_id=pid, reason="response_received", now=T0)  # cancelled before the close
        r1 = followups.add_custom(db, prospect_id=pid, due_on=date(2026, 11, 12), now=T0)
        r2 = followups.add_custom(db, prospect_id=pid, due_on=date(2026, 11, 5), now=T0)
        prospects.close(db, pid, "no_response", now=T1)
        assert db.get(Prospect, pid).stage_source == "sheet"  # the sheet may still move it
        ids = (early.id, r1.id, r2.id)
    sync(_person("New"), tabs=(PROSPECTS,), now=T2)
    with session_scope() as db:
        p = db.get(Prospect, pid)
        assert p.status == "open" and p.closed_at is None
        e, a, b = (db.get(FollowUp, i) for i in ids)
        assert (a.cancelled_at, a.cancel_reason, b.cancelled_at, b.cancel_reason) == (None, None, None, None)
        assert e.cancel_reason == "response_received" and e.cancelled_at is not None
        assert p.next_follow_up_on == date(2026, 11, 5)
        ev = [x for x in db.scalars(select(TimelineEvent).where(TimelineEvent.subject_type == "prospect", TimelineEvent.subject_id == pid,
                                                              TimelineEvent.kind == "follow_up_added")) if (x.data or {}).get("restored")]
        assert len(ev) == 1 and ev[0].actor == "sheet-sync" and ev[0].data["count"] == 2


def test_a_sheet_reopen_of_a_sheet_closed_prospect_without_followups_writes_no_restore_event(sync) -> None:  # type: ignore[no-untyped-def]
    sync(_person("Closed"), tabs=(PROSPECTS,))
    sync(_person("New"), tabs=(PROSPECTS,), now=T2)
    with session_scope() as db:
        p = db.scalar(select(Prospect).where(Prospect.sheet_status == "New"))
        assert p is not None and p.status == "open"
        ev = [x for x in db.scalars(select(TimelineEvent).where(TimelineEvent.kind == "follow_up_added")) if (x.data or {}).get("restored")]
        assert ev == []
