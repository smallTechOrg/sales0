"""SMA-265: per-person activity - follow-ups done, assigned to them (and by whom), assigned by them to others.

Every assignment and every follow-up a person marks done is written to ``member_log`` as it happens (rows are only
ever added: see the model). Metrics reads it for the page's date range. "Who did it" is the signed-in account.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from sales0.services._common import now_or
from sales0.db.models import Company, FollowUp, Lead, Prospect, TeamMember
from sales0.db.models.member_log import MemberLog
from sales0.services.crm.actor import Actor


def _company_name(db: Session, company_id: int | None) -> str | None:
    if company_id is None:
        return None
    co = db.get(Company, company_id)
    return co.name[:200] if co is not None and co.name else None


def company_of_follow_up(db: Session, f: FollowUp) -> int | None:
    pid = f.prospect_id
    if pid is None and f.lead_id is not None:
        ld = db.get(Lead, f.lead_id)
        pid = ld.prospect_id if ld is not None else None
    if pid is None:
        return None
    return db.scalar(select(Prospect.company_id).where(Prospect.id == pid))


def record_assignment(db: Session, *, subject: str, company_id: int | None, from_member_id: int | None,
                      to_member_id: int | None, actor: Actor, follow_up_id: int | None = None,
                      now: datetime | None = None) -> MemberLog | None:  # fmt: skip
    """One assignment or reassignment. Giving it to the person who already has it, or to nobody, is not one."""
    if to_member_id is None or to_member_id == from_member_id:
        return None
    row = MemberLog(kind="assigned", subject=subject, company_id=company_id, company_name=_company_name(db, company_id),
                    follow_up_id=follow_up_id, from_member_id=from_member_id, to_member_id=to_member_id,
                    actor_member_id=actor.member_id, actor_label=actor.label[:80], occurred_at=now_or(now))  # fmt: skip
    db.add(row)
    db.flush()
    return row


def record_follow_up_done(db: Session, f: FollowUp, actor: Actor, *, now: datetime | None = None) -> MemberLog | None:
    """A person marked a follow-up done (the automatic "earlier reminders are done too" are not counted)."""
    if actor.member_id is None:
        return None
    cid = company_of_follow_up(db, f)
    row = MemberLog(kind="follow_up_done", subject="follow_up", company_id=cid, company_name=_company_name(db, cid),
                    follow_up_id=f.id, actor_member_id=actor.member_id, actor_label=actor.label[:80], occurred_at=now_or(now))
    db.add(row)
    db.flush()
    return row


# ----------------------------------------------------------------------------- Metrics
@dataclass
class PersonRow:
    member_id: int
    name: str
    follow_ups_done: int = 0
    assigned_to: int = 0
    assigned_by: int = 0
    to_from: Counter[str] = field(default_factory=Counter)  # assigned to them: by whom -> n
    by_to: Counter[str] = field(default_factory=Counter)  # assigned by them: to whom -> n

    @staticmethod
    def names(c: Counter[str]) -> str:
        return ", ".join(f"{name} {n}" for name, n in sorted(c.items(), key=lambda kv: (-kv[1], kv[0])))


@dataclass
class PersonActivity:
    rows: list[PersonRow]
    partial: bool  # the range starts before the live record did: older assignments may be missing
    since: datetime | None


def person_activity(db: Session, start: datetime, end: datetime) -> PersonActivity:
    names = dict(db.execute(select(TeamMember.id, TeamMember.name)).all())
    active = [mid for mid, in db.execute(select(TeamMember.id).where(TeamMember.active.is_(True)).order_by(TeamMember.name)).all()]
    rows: dict[int, PersonRow] = {mid: PersonRow(mid, names[mid]) for mid in active}

    def row(mid: int) -> PersonRow:
        if mid not in rows:
            rows[mid] = PersonRow(mid, names.get(mid) or f"Member {mid}")
        return rows[mid]

    q = select(MemberLog).where(MemberLog.occurred_at >= start, MemberLog.occurred_at < end)
    for e in db.scalars(q):
        if e.kind == "follow_up_done" and e.actor_member_id is not None:
            row(e.actor_member_id).follow_ups_done += 1
        elif e.kind == "assigned" and e.to_member_id is not None:
            who = names.get(e.actor_member_id) if e.actor_member_id is not None else None
            r = row(e.to_member_id)
            r.assigned_to += 1
            r.to_from["themselves" if e.actor_member_id == e.to_member_id else (who or "unknown")] += 1
            if e.actor_member_id is not None and e.actor_member_id != e.to_member_id:
                b = row(e.actor_member_id)
                b.assigned_by += 1
                b.by_to[names.get(e.to_member_id) or f"Member {e.to_member_id}"] += 1
    since = db.scalar(select(func.min(MemberLog.created_at)).where(MemberLog.recovered.is_(False)))
    first_live = since
    partial = first_live is None or start < first_live
    ordered = sorted(rows.values(), key=lambda r: (-(r.follow_ups_done + r.assigned_to + r.assigned_by), r.name.lower()))
    return PersonActivity(rows=ordered, partial=partial, since=first_live)
