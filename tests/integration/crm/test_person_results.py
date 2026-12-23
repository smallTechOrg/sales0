"""SMA-268: per-person results. Responded goes to the last person who messaged before the reply (others get an assist),
the lead to that person, won to the lead's person with who sourced it; per offering; rates not under 20 contacted;
a channel filter; a later reassignment never moves credit."""

from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import select

from sales0.clock import utcnow
from sales0.db.engine import session_scope
from sales0.db.models import CompanyOffering, FollowUpNote, Offering, Prospect, StageEvent, TeamMember
from sales0.services.activity import credit
from sales0.services.crm import lifecycle, prospects
from sales0.services.crm.actor import Actor


def _note(db, pid: int, cid: int, mid: int, on: date, how: str) -> None:  # type: ignore[no-untyped-def]
    db.add(FollowUpNote(prospect_id=pid, company_id=cid, raw_text="sent", how=how, mediums=how, happened_on=on, actor_member_id=mid))


_ORIGIN = iter(range(900000, 999999))


def _stage(db, entity: str, cid: int, pid: int, to: str, at: datetime, mid: int | None) -> None:  # type: ignore[no-untyped-def]
    db.add(StageEvent(entity=entity, entity_id=pid, company_id=cid, prospect_id=pid, from_stage=None, to_stage=to, occurred_at=at,
                      actor="x", actor_member_id=mid, origin="timeline", origin_id=next(_ORIGIN)))


def test_credit_rules(db_url: str) -> None:
    today = utcnow().date()
    d = [today - timedelta(days=n) for n in (6, 5, 4, 3, 2)]
    with session_scope() as db:
        ann = TeamMember(name="Ann", email="ann@cr.test")
        bob = TeamMember(name="Bob", email="bob@cr.test")
        db.add_all([ann, bob])
        db.flush()
        off = db.scalars(select(Offering).order_by(Offering.id)).first()
        off_label = off.name
        p = db.get(Prospect, prospects.create_manual(db, name="Acme", actor=Actor("Ann", ann.id)).id)
        cid, pid = p.company_id, p.id
        db.add(CompanyOffering(company_id=cid, offering_id=off.id))
        _note(db, pid, cid, ann.id, d[0], "email")  # Ann writes first
        _note(db, pid, cid, bob.id, d[1], "linkedin")  # Bob writes last, then they reply
        p.responded_at = datetime.combine(d[2], datetime.min.time()).replace(tzinfo=utcnow().tzinfo) + timedelta(hours=15)
        _stage(db, "lead", cid, pid, "qualified", p.responded_at + timedelta(days=1), ann.id)  # Ann opens the lead
        _stage(db, "customer", cid, pid, "won", p.responded_at + timedelta(days=2), ann.id)
        ids = ann.id, bob.id
    a, _b = ids
    start, end = utcnow() - timedelta(days=10), utcnow() + timedelta(minutes=1)
    with session_scope() as db:
        lifecycle.set_owner(db, cid, a, actor=Actor("Ann", a))  # a later reassignment moves nothing
        res = credit.build(db, start, end)
        (off_name, rows), = res.by_offering
        assert off_name == off_label
        by = {r.name: r for r in rows}
        assert (len(by["Bob"].contacted), len(by["Bob"].responded), len(by["Bob"].leads), len(by["Bob"].won)) == (1, 1, 1, 1)
        assert (len(by["Ann"].contacted), len(by["Ann"].responded), len(by["Ann"].assists), len(by["Ann"].leads)) == (1, 0, 1, 0)
        assert by["Bob"].response_rate is None and not by["Bob"].comparable  # under 20 contacted: no comparison
        assert [(w.company, w.converted_by, w.sourced_by) for w in res.wins] == [("Acme", "Bob", "Ann")]
        # channel filter: on email only Ann contacted; the reply came after Bob's LinkedIn message
        em = credit.build(db, start, end, channel="email")
        by_e = {r.name: r for _o, rs in em.by_offering for r in rs}
        assert set(by_e) == {"Ann"} and len(by_e["Ann"].contacted) == 1 and not by_e["Ann"].responded
        li = {r.name: r for _o, rs in credit.build(db, start, end, channel="linkedin").by_offering for r in rs}
        assert len(li["Bob"].responded) == 1 and len(li["Bob"].won) == 1


def test_rates_show_from_twenty_contacted(db_url: str) -> None:
    with session_scope() as db:
        m = TeamMember(name="Cat", email="cat@cr.test")
        db.add(m)
        db.flush()
        for i in range(20):
            p = db.get(Prospect, prospects.create_manual(db, name=f"Co {i}").id)
            _note(db, p.id, p.company_id, m.id, utcnow().date() - timedelta(days=1), "email")
            if i < 5:
                p.responded_at = utcnow()
    with session_scope() as db:
        res = credit.build(db, utcnow() - timedelta(days=5), utcnow() + timedelta(minutes=1))
        (_off, rows), = res.by_offering
        assert rows[0].comparable and rows[0].response_rate == 25 and len(res.totals[0].contacted) == 20
