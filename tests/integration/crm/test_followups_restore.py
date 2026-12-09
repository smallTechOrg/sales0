"""SMA-166: re-opening a closed company / prospect / lead restores the follow-ups that close cancelled.

Every scenario goes through the real service paths the UI uses: ``prospects.close`` / ``prospects.reopen`` (pipeline
Close / Reopen), ``leads.move_stage`` (board drag to a terminal stage and back), ``lifecycle.go_off_ramp`` /
``lifecycle.reopen`` (company page Close / Reopen)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from sales0.db.models import Company, Enquiry, FollowUp, Lead, Prospect, TimelineEvent
from sales0.services.crm import flags, followups, leads, lifecycle, prospects
from sales0.services.crm.actor import Actor
from tests.integration.crm import helpers as h

D = h.T0
ANA = Actor("Ana", None)


def _company(db, name: str = "Acme Training"):
    e = h.enquiry(db, profile_row=h.profile(db, slug=f"in/r{next(h._ids)}"), company=name)
    v = prospects.ensure_for_enquiry(db, e.id, now=D)
    db.flush()
    co = db.get(Company, db.get(Enquiry, e.id).company_id)
    return v, co


def _contacted_with_custom(db, name: str = "Acme Training"):
    """Contacted on D (auto reminders at D+3 / D+7 / D+14) plus a custom reminder on D+5."""
    v, co = _company(db, name)
    prospects.mark_contacted(db, v.id, when=D, now=D)
    followups.add_custom(db, prospect_id=v.id, due_on=h.day(5), note="call Asha", now=D)
    return v, co


def _rows(db, *, prospect_id=None, lead_id=None) -> dict[str, FollowUp]:
    col = FollowUp.prospect_id == prospect_id if prospect_id is not None else FollowUp.lead_id == lead_id
    return {f.kind: f for f in db.scalars(select(FollowUp).where(col))}


def _restore_events(db, subject_type: str, subject_id: int) -> list[TimelineEvent]:
    rows = db.scalars(select(TimelineEvent).where(TimelineEvent.subject_type == subject_type, TimelineEvent.subject_id == subject_id,
                                                  TimelineEvent.kind == "follow_up_added"))
    return [e for e in rows if (e.data or {}).get("restored")]


def test_company_close_not_interested_then_reopen_restores_open_followups(db) -> None:
    v, co = _contacted_with_custom(db)
    rows = _rows(db, prospect_id=v.id)
    assert set(rows) == {"follow_up_1", "follow_up_2", "final_follow_up", "custom"}
    due = {k: f.due_on for k, f in rows.items()}
    followups.complete(db, rows["follow_up_1"].id, channel="email", now=D + timedelta(days=3))

    lifecycle.go_off_ramp(db, co.id, "not_interested", actor=ANA, now=D + timedelta(days=4))
    for k in ("follow_up_2", "final_follow_up", "custom"):
        db.refresh(rows[k])
        assert (rows[k].cancel_reason, rows[k].cancelled_at is not None) == ("prospect_closed", True)

    lifecycle.reopen(db, co.id, actor=ANA, now=D + timedelta(days=10))
    db.refresh(co)
    assert co.off_ramp is None
    rows = _rows(db, prospect_id=v.id)
    for k in ("follow_up_2", "final_follow_up", "custom"):
        f = rows[k]
        assert (f.cancelled_at, f.cancel_reason, f.done_at, f.due_on) == (None, None, None, due[k])
    assert rows["follow_up_1"].done_at is not None and rows["follow_up_1"].cancelled_at is None  # done stays done
    # the restored past-due ones are Overdue right away (dates not moved)
    panel = followups.list_due(db, today=h.day(10))
    assert {f.id for f in panel.overdue} == {rows["custom"].id, rows["follow_up_2"].id}
    assert prospects.get_prospect(db, v.id).next_follow_up_on == due["custom"]
    shown = {f.id for f in followups.for_prospect(db, v.id, today=h.day(10)) if f.done_at is None}
    assert shown == {rows["follow_up_2"].id, rows["final_follow_up"].id, rows["custom"].id}
    ev = _restore_events(db, "prospect", v.id)
    assert len(ev) == 1
    assert ev[0].data["count"] == 3 and ev[0].data["reason"] == "prospect_closed"
    assert ev[0].body == "3 follow-up(s) restored (reopened)" and ev[0].actor == "Ana"
    assert sorted(ev[0].data["follow_up_ids"]) == sorted(rows[k].id for k in ("follow_up_2", "final_follow_up", "custom"))


def test_pipeline_close_and_reopen_keeps_response_received_cancelled(db) -> None:
    v, _ = _company(db)
    early = followups.add_custom(db, prospect_id=v.id, due_on=h.day(2), now=D)
    prospects.record_response(db, v.id, now=D + timedelta(days=1))
    later = followups.add_custom(db, prospect_id=v.id, due_on=h.day(6), now=D + timedelta(days=1))
    prospects.close(db, v.id, "not_interested", now=D + timedelta(days=2))
    prospects.reopen(db, v.id, now=D + timedelta(days=3))
    e, la = db.get(FollowUp, early.id), db.get(FollowUp, later.id)
    assert e.cancel_reason == "response_received" and e.cancelled_at is not None
    assert la.cancelled_at is None and la.cancel_reason is None


def test_do_not_contact_admin_reopen_restores(db) -> None:
    v, co = _contacted_with_custom(db, "Quiet Co")
    lifecycle.go_off_ramp(db, co.id, "do_not_contact", reason="asked to stop", now=D + timedelta(days=1))
    assert all(f.cancel_reason == "do_not_contact" for f in _rows(db, prospect_id=v.id).values())
    lifecycle.reopen(db, co.id, is_admin=True, now=D + timedelta(days=2))
    rows = _rows(db, prospect_id=v.id)
    assert len(rows) == 4 and all(f.cancelled_at is None and f.cancel_reason is None for f in rows.values())
    ev = _restore_events(db, "prospect", v.id)
    assert len(ev) == 1 and ev[0].data["reason"] == "do_not_contact" and ev[0].data["count"] == 4


def test_lead_lost_then_back_to_an_open_stage_restores_on_the_lead(db) -> None:
    v, _ = _company(db, "Lead Co")
    prospects.mark_contacted(db, v.id, when=D, now=D)
    prospects.record_response(db, v.id, now=D + timedelta(hours=1))
    ld = leads.convert(db, v.id, now=D + timedelta(days=1))
    c = followups.add_custom(db, lead_id=ld.id, due_on=h.day(6), note="send proposal", now=D + timedelta(days=1))
    leads.move_stage(db, ld.id, "lost", now=D + timedelta(days=2))
    f = db.get(FollowUp, c.id)
    assert f.cancel_reason == "lead_lost"
    leads.move_stage(db, ld.id, "engaged", now=D + timedelta(days=3))
    db.refresh(f)
    assert (f.cancelled_at, f.cancel_reason, f.lead_id) == (None, None, ld.id)
    assert [x.id for x in followups.for_lead(db, ld.id)] == [c.id]
    ev = _restore_events(db, "lead", ld.id)
    assert len(ev) == 1 and ev[0].data["reason"] == "lead_lost" and ev[0].data["count"] == 1
    # terminal -> terminal (lost -> won style) does not restore: only a move back to an open stage does
    leads.move_stage(db, ld.id, "no_response", now=D + timedelta(days=4))
    leads.move_stage(db, ld.id, "lost", now=D + timedelta(days=5))
    db.refresh(f)
    assert f.cancel_reason == "lead_no_response"


def test_dormant_lead_company_reopen_reattaches_to_the_fresh_prospect(db) -> None:
    v, co = _company(db, "Dormant Co")
    lifecycle.mark_lead(db, co.id, now=D + timedelta(days=1))
    ld = db.scalar(select(Lead).where(Lead.prospect_id == v.id))
    c = followups.add_custom(db, lead_id=ld.id, due_on=h.day(8), now=D + timedelta(days=1))
    lifecycle.go_off_ramp(db, co.id, "dormant", now=D + timedelta(days=2))
    db.refresh(ld)
    assert ld.stage == "no_response" and db.get(FollowUp, c.id).cancel_reason == "lead_no_response"
    lifecycle.reopen(db, co.id, actor=ANA, now=D + timedelta(days=3))
    fresh = db.scalar(select(Prospect).where(Prospect.company_id == co.id, Prospect.status == "open"))
    assert fresh is not None and fresh.id != v.id
    f = db.get(FollowUp, c.id)
    assert (f.cancelled_at, f.cancel_reason, f.lead_id, f.prospect_id) == (None, None, None, fresh.id)
    assert c.id in {x.id for x in followups.for_prospect(db, fresh.id)}
    assert lifecycle.primary_prospect(db, co.id).id == fresh.id  # the company page #follow-ups lists this prospect
    db.refresh(fresh)
    assert fresh.next_follow_up_on == h.day(8)
    ev = _restore_events(db, "prospect", fresh.id)
    assert len(ev) == 1 and ev[0].data["reason"] == "lead_no_response"


def test_no_follow_up_flag_blocks_the_restore(db) -> None:
    v, _ = _contacted_with_custom(db, "Flag Co")
    prospects.close(db, v.id, "not_interested", now=D + timedelta(days=1))
    flags.set_flag(db, "prospect", v.id, "no_follow_up", source="user", now=D + timedelta(days=1))
    prospects.reopen(db, v.id, now=D + timedelta(days=2))
    assert all(f.cancel_reason == "prospect_closed" for f in _rows(db, prospect_id=v.id).values())
    assert _restore_events(db, "prospect", v.id) == []


def test_two_closes_only_restore_what_the_last_close_cancelled(db) -> None:
    v, _ = _company(db, "Twice Co")
    a = followups.add_custom(db, prospect_id=v.id, due_on=h.day(9), now=D)
    prospects.close(db, v.id, "not_interested", now=D + timedelta(days=1))  # T1
    prospects.reopen(db, v.id, now=D + timedelta(days=2))
    assert db.get(FollowUp, a.id).cancelled_at is None
    prospects.record_response(db, v.id, now=D + timedelta(days=3))
    b = followups.add_custom(db, prospect_id=v.id, due_on=h.day(10), now=D + timedelta(days=3))
    prospects.close(db, v.id, "not_interested", now=D + timedelta(days=4))  # T2
    prospects.reopen(db, v.id, now=D + timedelta(days=5))
    assert db.get(FollowUp, a.id).cancel_reason == "response_received"
    assert db.get(FollowUp, b.id).cancelled_at is None


def test_old_cancellation_with_the_same_reason_is_not_restored(db) -> None:
    """A follow-up cancelled with ``prospect_closed`` before the latest close (cancelled_at < close stamp) stays."""
    v, _ = _company(db, "Old Co")
    old = followups.add_custom(db, prospect_id=v.id, due_on=h.day(9), now=D)
    prospects.close(db, v.id, "not_interested", now=D + timedelta(days=1))
    f = db.get(FollowUp, old.id)
    # simulate a cancellation left over from before this change (no backfill): reopen without restoring it
    p = db.get(Prospect, v.id)
    p.status, p.closed_reason, p.closed_at = "open", None, None
    db.flush()
    prospects.close(db, v.id, "not_interested", now=D + timedelta(days=4))
    prospects.reopen(db, v.id, now=D + timedelta(days=5))
    db.refresh(f)
    assert f.cancel_reason == "prospect_closed"
    assert _restore_events(db, "prospect", v.id) == []


def test_restore_cancelled_contract(db) -> None:
    v, _ = _company(db, "Contract Co")
    assert followups.restore_cancelled(db, prospect_id=v.id, reasons=("prospect_closed",), since=None, actor=ANA) == 0
    with pytest.raises(ValueError):
        followups.restore_cancelled(db, prospect_id=v.id, lead_id=1, reasons=("x",), since=D, actor=ANA)
    with pytest.raises(ValueError):
        followups.restore_cancelled(db, reasons=("x",), since=D, actor=ANA)
    # reopening an already-open prospect is a no-op (nothing restored, no event)
    prospects.reopen(db, v.id, now=D)
    assert _restore_events(db, "prospect", v.id) == []


# ---------------------------------------------------------------------------- re-audit: every route that reopens work
def _lead_with_custom(db, name: str):
    v, co = _company(db, name)
    prospects.mark_contacted(db, v.id, when=D, now=D)
    prospects.record_response(db, v.id, now=D + timedelta(hours=1))
    ld = db.get(Lead, leads.convert(db, v.id, now=D + timedelta(days=1)).id)
    c = followups.add_custom(db, lead_id=ld.id, due_on=h.day(6), note="send proposal", now=D + timedelta(days=1))
    return v, co, ld, c


def test_lead_lost_then_no_response_then_open_restores_the_lead_lost_ones(db) -> None:
    """closed_at is set on the FIRST terminal move only, so the follow-ups keep ``lead_lost``."""
    _, _, ld, c = _lead_with_custom(db, "Twice Lead Co")
    leads.move_stage(db, ld.id, "lost", now=D + timedelta(days=2))
    leads.move_stage(db, ld.id, "no_response", now=D + timedelta(days=3))
    db.refresh(ld)
    assert ld.closed_at is not None and db.get(FollowUp, c.id).cancel_reason == "lead_lost"
    leads.move_stage(db, ld.id, "engaged", actor=ANA, now=D + timedelta(days=4))
    f = db.get(FollowUp, c.id)
    db.refresh(f)
    assert (f.cancelled_at, f.cancel_reason, f.lead_id, f.due_on) == (None, None, ld.id, h.day(6))
    ev = _restore_events(db, "lead", ld.id)
    assert len(ev) == 1 and ev[0].data["reason"] == "lead_lost" and ev[0].actor == "Ana"


def test_lead_lost_then_no_response_company_reopen_moves_them_to_the_fresh_prospect(db) -> None:
    v, co, ld, c = _lead_with_custom(db, "Twice Fresh Co")
    lifecycle.go_off_ramp(db, co.id, "not_interested", now=D + timedelta(days=2))  # lead -> lost
    leads.move_stage(db, ld.id, "no_response", now=D + timedelta(days=3))
    db.refresh(ld)
    assert ld.stage == "no_response" and db.get(FollowUp, c.id).cancel_reason == "lead_lost"
    lifecycle.reopen(db, co.id, actor=ANA, now=D + timedelta(days=4))
    fresh = db.scalar(select(Prospect).where(Prospect.company_id == co.id, Prospect.status == "open"))
    assert fresh is not None and fresh.id != v.id
    f = db.get(FollowUp, c.id)
    db.refresh(f)
    assert (f.cancelled_at, f.cancel_reason, f.lead_id, f.prospect_id) == (None, None, None, fresh.id)


def test_moving_a_closed_lead_company_to_a_lead_column_restores_onto_the_new_lead(db) -> None:
    v, co, ld, c = _lead_with_custom(db, "Board Lead Co")
    lifecycle.go_off_ramp(db, co.id, "not_interested", now=D + timedelta(days=2))  # lead -> lost
    assert db.get(FollowUp, c.id).cancel_reason == "lead_lost"
    lifecycle.move_to(db, co.id, "lead:qualified", actor=ANA, now=D + timedelta(days=3))
    new = lifecycle.open_lead_of(db, co.id)
    assert new is not None and new.id != ld.id
    f = db.get(FollowUp, c.id)
    db.refresh(f)
    assert (f.cancelled_at, f.cancel_reason, f.lead_id, f.prospect_id, f.due_on) == (None, None, new.id, None, h.day(6))
    assert [x.id for x in followups.for_lead(db, new.id)] == [c.id]  # the company page #follow-ups lists the open lead's
    ev = _restore_events(db, "lead", new.id)
    assert len(ev) == 1 and ev[0].data["reason"] == "lead_lost" and ev[0].data["count"] == 1 and ev[0].actor == "Ana"


def test_mark_lead_without_a_closed_lead_restores_nothing_onto_the_new_lead(db) -> None:
    v, co = _company(db, "First Lead Co")
    followups.add_custom(db, prospect_id=v.id, due_on=h.day(4), now=D)
    lifecycle.mark_lead(db, co.id, now=D + timedelta(days=1))
    new = lifecycle.open_lead_of(db, co.id)
    assert followups.for_lead(db, new.id) == [] and _restore_events(db, "lead", new.id) == []


def test_restart_reopening_another_row_also_brings_back_the_closed_lead_followups(db) -> None:
    """Row B carries the open lead; row A (a second prospect row) was closed earlier; then the company is closed Dormant,
    which closes the lead (its close IS the company's current close). The restart reopens row A (the latest closed
    prospect row) and the lead's reminder comes back on it, as do row A's own."""
    b, co = _company(db, "Two Rows Co")
    lifecycle.mark_lead(db, co.id, now=D + timedelta(days=1))
    ld = db.scalar(select(Lead).where(Lead.prospect_id == b.id))
    lc = followups.add_custom(db, lead_id=ld.id, due_on=h.day(8), now=D + timedelta(days=1))
    a = Prospect(kind="company_enquiry", name="Two Rows Co", company_id=co.id, stage="contacted", stage_source="app",
                 status="open", source="manual", actor="team", created_at=D + timedelta(days=1), updated_at=D + timedelta(days=1))
    db.add(a)
    db.flush()
    ac = followups.add_custom(db, prospect_id=a.id, due_on=h.day(9), now=D + timedelta(days=1))
    prospects.close(db, a.id, "not_interested", now=D + timedelta(days=2))
    assert db.get(FollowUp, ac.id).cancel_reason == "prospect_closed"
    lifecycle.go_off_ramp(db, co.id, "dormant", now=D + timedelta(days=4))  # lead -> no_response
    db.refresh(co)
    db.refresh(ld)
    assert co.off_ramp == "dormant" and ld.stage == "no_response" and co.off_ramp_at == ld.closed_at
    lifecycle.reopen(db, co.id, actor=ANA, now=D + timedelta(days=5))
    db.refresh(a)
    assert a.status == "open"
    f_a, f_l = db.get(FollowUp, ac.id), db.get(FollowUp, lc.id)
    db.refresh(f_a)
    db.refresh(f_l)
    assert (f_a.cancelled_at, f_a.prospect_id) == (None, a.id)
    assert (f_l.cancelled_at, f_l.cancel_reason, f_l.lead_id, f_l.prospect_id) == (None, None, None, a.id)
    db.refresh(a)
    assert a.next_follow_up_on == h.day(8)


def test_a_lead_closed_before_another_row_was_worked_and_closed_stays_cancelled(db) -> None:
    """The lead closed No response on D+2, then a second prospect row was worked and closed on D+4: the company's
    current close is the D+4 one, so the reopen brings back row A's reminders but not the old lead's."""
    b, co = _company(db, "Two Rows Stale Co")
    lifecycle.mark_lead(db, co.id, now=D + timedelta(days=1))
    ld = db.scalar(select(Lead).where(Lead.prospect_id == b.id))
    lc = followups.add_custom(db, lead_id=ld.id, due_on=h.day(8), now=D + timedelta(days=1))
    lifecycle.go_off_ramp(db, co.id, "dormant", now=D + timedelta(days=2))  # lead -> no_response
    a = Prospect(kind="company_enquiry", name="Two Rows Stale Co", company_id=co.id, stage="contacted", stage_source="app",
                 status="open", source="manual", actor="team", created_at=D + timedelta(days=3), updated_at=D + timedelta(days=3))
    db.add(a)
    db.flush()
    ac = followups.add_custom(db, prospect_id=a.id, due_on=h.day(9), now=D + timedelta(days=3))
    prospects.close(db, a.id, "not_interested", now=D + timedelta(days=4))
    lifecycle.reopen(db, co.id, actor=ANA, now=D + timedelta(days=5))
    f_a, f_l = db.get(FollowUp, ac.id), db.get(FollowUp, lc.id)
    db.refresh(f_a)
    db.refresh(f_l)
    assert (f_a.cancelled_at, f_a.prospect_id) == (None, a.id)
    assert (f_l.cancel_reason, f_l.lead_id, f_l.prospect_id) == ("lead_no_response", ld.id, None)


def test_restore_cancelled_takes_at_most_one_move_target(db) -> None:
    v, _ = _company(db, "Two Targets Co")
    with pytest.raises(ValueError):
        followups.restore_cancelled(db, prospect_id=v.id, reasons=("prospect_closed",), since=D, move_to_prospect_id=v.id,
                                    move_to_lead_id=1, actor=ANA)


# ---------------------------------------------------------------------------- only the close being undone comes back
def test_a_lead_closed_before_the_current_close_does_not_come_back(db) -> None:
    """Lead lost on D+2, the company worked again and closed Dormant on D+60, reopened D+61: the D+2 reminder is not
    part of the close being undone, so it stays cancelled (it would otherwise come back weeks Overdue)."""
    v, co, ld, c = _lead_with_custom(db, "Stale Lead Co")
    lifecycle.go_off_ramp(db, co.id, "not_interested", now=D + timedelta(days=2))  # lead -> lost
    lifecycle.move_to(db, co.id, "prospect:contacted", now=D + timedelta(days=3))  # restart: the reminder comes back...
    f = db.get(FollowUp, c.id)
    db.refresh(f)
    # ...but simulate a pre-change (legacy) lead whose reminder stayed cancelled on the lead
    f.cancelled_at, f.cancel_reason, f.lead_id, f.prospect_id = D + timedelta(days=2), "lead_lost", ld.id, None
    db.flush()
    lifecycle.go_off_ramp(db, co.id, "dormant", now=D + timedelta(days=60))
    lifecycle.reopen(db, co.id, actor=ANA, now=D + timedelta(days=61))
    db.refresh(f)
    assert (f.cancel_reason, f.lead_id, f.prospect_id) == ("lead_lost", ld.id, None)
    assert f.cancelled_at is not None
    assert c.id not in {x.id for x in followups.list_due(db, today=h.day(61)).overdue}


def test_a_lead_closed_before_the_current_close_is_not_brought_onto_a_new_lead(db) -> None:
    v, co, ld, c = _lead_with_custom(db, "Stale Board Co")
    lifecycle.go_off_ramp(db, co.id, "not_interested", now=D + timedelta(days=2))
    lifecycle.move_to(db, co.id, "prospect:contacted", now=D + timedelta(days=3))
    f = db.get(FollowUp, c.id)
    db.refresh(f)
    f.cancelled_at, f.cancel_reason, f.lead_id, f.prospect_id = D + timedelta(days=2), "lead_lost", ld.id, None
    db.flush()
    lifecycle.go_off_ramp(db, co.id, "dormant", now=D + timedelta(days=60))
    lifecycle.move_to(db, co.id, "lead:qualified", actor=ANA, now=D + timedelta(days=61))
    new = lifecycle.open_lead_of(db, co.id)
    assert new is not None and new.id != ld.id
    db.refresh(f)
    assert (f.cancel_reason, f.lead_id) == ("lead_lost", ld.id)
    assert followups.for_lead(db, new.id) == [] and _restore_events(db, "lead", new.id) == []


def test_a_lead_closed_by_the_company_close_itself_comes_back_on_reopen(db) -> None:
    """Prospect-stage company Not interested while its lead is open: the same action closes the lead, so the lead's close
    IS the close being undone and its reminder returns (on the fresh prospect)."""
    v, co, ld, c = _lead_with_custom(db, "Same Action Co")
    lifecycle.go_off_ramp(db, co.id, "not_interested", now=D + timedelta(days=2))
    db.refresh(ld)
    db.refresh(co)
    assert ld.stage == "lost" and co.off_ramp == "not_interested" and co.off_ramp_at == ld.closed_at
    lifecycle.reopen(db, co.id, actor=ANA, now=D + timedelta(days=3))
    fresh = db.scalar(select(Prospect).where(Prospect.company_id == co.id, Prospect.status == "open"))
    f = db.get(FollowUp, c.id)
    db.refresh(f)
    assert (f.cancelled_at, f.cancel_reason, f.lead_id, f.prospect_id) == (None, None, None, fresh.id)


def test_a_company_with_no_current_close_brings_back_nothing_from_old_leads(db) -> None:
    """An open prospect company (no off-ramp) marked Lead: a long-closed lead's reminders are not revived."""
    v, co, ld, c = _lead_with_custom(db, "Live Again Co")
    leads.move_stage(db, ld.id, "lost", now=D + timedelta(days=2))
    db.refresh(co)
    assert co.off_ramp == "not_interested"
    fresh = Prospect(kind="company_enquiry", name="Live Again Co", company_id=co.id, stage="contacted", stage_source="app",
                     status="open", source="manual", actor="team", created_at=D + timedelta(days=3), updated_at=D + timedelta(days=3))
    db.add(fresh)
    db.flush()
    from sales0.db import company_projection
    company_projection.recompute(db.connection(), {co.id})
    db.refresh(co)
    assert co.off_ramp is None and co.stage == "prospect"
    lifecycle.mark_lead(db, co.id, now=D + timedelta(days=30))
    new = lifecycle.open_lead_of(db, co.id)
    f = db.get(FollowUp, c.id)
    db.refresh(f)
    assert (f.cancel_reason, f.lead_id) == ("lead_lost", ld.id)
    assert followups.for_lead(db, new.id) == []
