"""SMA-270: which enquiries got a real reply, became a lead or were won - what the AI keyword ideas learn from.

"Replied" is the same detection as Metrics (``activity.touches.responses``: a response recorded on the prospect, a
human email reply, a reply read from a follow-up or note, a lead opened, a meeting held, a counted Gmail reply), never
just "contacted". An enquiry is linked to its prospect (``Prospect.origin_enquiry_id``) and its company.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.db.models import Company, Enquiry, Lead, Prospect, StageEvent


@dataclass
class Engagement:
    replied: bool = False
    lead: bool = False
    won: bool = False

    @property
    def score(self) -> int:  # most engaged first
        return 4 * self.won + 2 * self.lead + self.replied


@dataclass
class OfferingCounts:
    replied: int = 0
    leads: int = 0
    won: int = 0


def engagement(db: Session) -> dict[int, Engagement]:
    """enquiry id -> its engagement, for every enquiry that got at least a real reply."""
    from sales0.services.activity import touches

    prospect_of: dict[int, list[int]] = defaultdict(list)
    company_of_prospect: dict[int, int | None] = {}
    for pid, eid, cid in db.execute(select(Prospect.id, Prospect.origin_enquiry_id, Prospect.company_id)):
        company_of_prospect[pid] = cid
        if eid is not None:
            prospect_of[eid].append(pid)
    replied_p: set[int] = set()
    replied_c: set[int] = set()
    for t in touches.responses(db):
        if t.prospect_id is not None:
            replied_p.add(t.prospect_id)
            if company_of_prospect.get(t.prospect_id):
                replied_c.add(company_of_prospect[t.prospect_id])  # type: ignore[arg-type]
        if t.company_id is not None:
            replied_c.add(t.company_id)
    lead_p: set[int] = set()
    lead_c: set[int] = set()
    won_p: set[int] = set()
    won_c: set[int] = set()
    for pid, cid, stage in db.execute(select(Lead.prospect_id, Lead.company_id, Lead.stage)):
        lead_p.add(pid)
        if cid:
            lead_c.add(cid)
        if stage == "won":
            won_p.add(pid)
            if cid:
                won_c.add(cid)
    for cid, entity in db.execute(select(StageEvent.company_id, StageEvent.entity)
                                  .where(StageEvent.entity.in_(("lead", "customer")), StageEvent.company_id.is_not(None))):
        (won_c if entity == "customer" else lead_c).add(cid)
    for (cid,) in db.execute(select(Company.id).where(Company.stage == "client")):
        won_c.add(cid)
    out: dict[int, Engagement] = {}
    for eid, cid in db.execute(select(Enquiry.id, Enquiry.company_id)):
        pids = prospect_of.get(eid, [])
        cids = {cid} | {company_of_prospect.get(p) for p in pids}
        cids.discard(None)

        def hit(ps: set[int], cs: set[int]) -> bool:
            return any(p in ps for p in pids) or any(c in cs for c in cids)

        e = Engagement(replied=hit(replied_p, replied_c), lead=hit(lead_p, lead_c), won=hit(won_p, won_c))
        e.lead = e.lead or e.won
        e.replied = e.replied or e.lead  # a lead or a win is a reply
        if e.replied:
            out[eid] = e
    return out


def by_offering(db: Session, eng: dict[int, Engagement] | None = None) -> dict[int, OfferingCounts]:
    """offering id -> replied / lead / won enquiry counts (the offering a person set, else the AI's pick)."""
    eng = engagement(db) if eng is None else eng
    out: dict[int, OfferingCounts] = defaultdict(OfferingCounts)
    if not eng:
        return out
    for eid, oid, ai_oid in db.execute(select(Enquiry.id, Enquiry.offering_id, Enquiry.ai_offering_id).where(Enquiry.id.in_(list(eng)))):
        o = oid or ai_oid
        if o is None:
            continue
        e = eng[eid]
        c = out[o]
        c.replied += 1
        c.leads += e.lead
        c.won += e.won
    return out


__all__ = ["Engagement", "OfferingCounts", "by_offering", "engagement"]
