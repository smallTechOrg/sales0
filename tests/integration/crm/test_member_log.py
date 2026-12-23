"""SMA-265: per-person activity. Every assignment and follow-up done is kept for good (closing, reopening, stage moves
and deleting the company leave the record alone) and Metrics counts it for the page's date range."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select

from sales0.clock import utcnow
from sales0.db.engine import session_scope
from sales0.db.models import Company, FollowUp, Prospect, TeamMember
from sales0.db.models.member_log import MemberLog
from sales0.services.activity import member_log
from sales0.services.crm import followups, lifecycle, prospects
from sales0.services.crm.actor import Actor


def _member(db, name: str) -> TeamMember:  # type: ignore[no-untyped-def]
    m = TeamMember(name=name, email=f"{name.lower()}@example.test")
    db.add(m)
    db.flush()
    return m


def test_assignments_and_follow_ups_done(db_url: str) -> None:
    with session_scope() as db:
        ann, bob, cat = _member(db, "Ann"), _member(db, "Bob"), _member(db, "Cat")
        p = db.get(Prospect, prospects.create_manual(db, name="Acme").id)
        cid, pid = p.company_id, p.id
        ids = ann.id, bob.id, cat.id
    a, b, c = ids
    as_ann, as_bob = Actor("Ann", member_id=a), Actor("Bob", member_id=b)
    with session_scope() as db:
        lifecycle.set_owner(db, cid, b, actor=as_ann)  # Ann gives Acme to Bob
        lifecycle.set_owner(db, cid, b, actor=as_ann)  # the same person again: not counted
        lifecycle.set_owner(db, cid, c, actor=as_bob)  # Bob passes it to Cat
        lifecycle.set_owner(db, cid, None, actor=as_bob)  # cleared: not an assignment
        f = followups.add_custom(db, prospect_id=pid, due_on=date.today() + timedelta(days=2), actor=as_ann, assignee_member_id=b)
        followups.add_custom(db, prospect_id=pid, due_on=date.today() + timedelta(days=3), actor=as_ann)  # her own: not counted
        followups.assign(db, f.id, c, actor=as_bob)
        followups.complete(db, f.id, actor=Actor("Cat", member_id=c), channel="email")
    with session_scope() as db:
        rows = list(db.scalars(select(MemberLog).order_by(MemberLog.id)))
        assert [(r.kind, r.subject, r.from_member_id, r.to_member_id, r.actor_member_id) for r in rows] == [
            ("assigned", "company", None, b, a), ("assigned", "company", b, c, b),
            ("assigned", "follow_up", None, b, a), ("assigned", "follow_up", b, c, b), ("follow_up_done", "follow_up", None, None, c),
        ]
        assert {r.company_id for r in rows} == {cid} and {r.company_name for r in rows} == {"Acme"}
        # the record survives the company being closed, reopened and deleted
        lifecycle.go_off_ramp(db, cid, "not_interested")
        lifecycle.reopen(db, cid)
        for fu in db.scalars(select(FollowUp)):
            db.delete(fu)
        db.delete(db.get(Prospect, pid))
        db.delete(db.get(Company, cid))
    with session_scope() as db:
        assert db.query(MemberLog).count() == 5
        act = member_log.person_activity(db, utcnow() - timedelta(days=1), utcnow() + timedelta(minutes=1))
        by = {r.name: r for r in act.rows}
        assert (by["Ann"].follow_ups_done, by["Ann"].assigned_to, by["Ann"].assigned_by) == (0, 0, 2)
        assert (by["Bob"].assigned_to, by["Bob"].assigned_by, dict(by["Bob"].to_from)) == (2, 2, {"Ann": 2})
        assert (by["Cat"].follow_ups_done, by["Cat"].assigned_to, dict(by["Cat"].to_from)) == (1, 2, {"Bob": 2})
        assert dict(by["Ann"].by_to) == {"Bob": 2} and dict(by["Bob"].by_to) == {"Cat": 2}
        assert not act.partial or act.since is not None
        # outside the range: nothing
        old = member_log.person_activity(db, datetime(2020, 1, 1, tzinfo=utcnow().tzinfo), datetime(2020, 2, 1, tzinfo=utcnow().tzinfo))
        assert all(r.follow_ups_done == r.assigned_to == r.assigned_by == 0 for r in old.rows) and old.partial
