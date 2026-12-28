"""SMA-274: the Metrics top line - which work is getting responses, and who owns it.

The companies that came in during the period (enquiry sourcing: enquiries added; prospect outreach: companies first
contacted) and how far each has got since: Responded (any real reply, the Metrics detection) -> Meaningful engagement
(a meeting held or pricing asked) -> Lead -> Won, plus Lost (a lead that did not convert). Each company counts once at
each step, and a company further along is included in the earlier steps, so the drop-offs between steps add up and the
rows behind a number add up to it.

Filters: the page's period and offering (already applied to the facts), the pipeline, and the company's current owner.
Profiles and proposals are one number of decks (by date of creation); decks have no company, so owner and pipeline do
not apply to them.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc
from sales0.db.models import (
    ActivityEvent, Client, Company, CompanyOffering, Enquiry, Lead, Meeting, Offering, Prospect, StageEvent, TeamMember,
)
from sales0.db.models.analytics import MIN_CONFIDENCE

PIPELINES = {"enquiry": "Enquiry sourcing", "outreach": "Prospect outreach"}
LEVELS = ("Added", "Replied", "Meeting or pricing", "Lead", "Won")  # "Progress" in the tables
STEP_KEYS = ("added", "responded", "engaged", "leads", "won")
DROPS = {"d0": "No reply yet", "d1": "Replied, but no meeting or pricing interest", "d2": "Showed interest, not yet a lead",
         "d3": "Lead, not yet won"}
SORTS = ("company", "owner", "stage", "progress", "date", "why")
COLUMNS = ("Added / contacted", "Responded", "Engaged", "Leads", "Won", "Lost")
GROUP_BY = ("owner", "offering")
LOST = ("lost", "no_response")


@dataclass
class Row:
    key: str
    company_id: int | None
    company: str
    contact: str
    offering: str
    pipeline: str
    owner: str
    stage: str  # current stage
    level: int
    lost: bool
    change: str = ""
    previous: str = ""  # the stage before the last change
    date: datetime | None = None
    moved_by: str = ""
    why: str = ""
    href: str = ""

    @property
    def progress(self) -> str:
        return LEVELS[self.level]


@dataclass
class Step:
    key: str
    label: str
    count: int
    pct_prev: int | None
    hint: str = ""


@dataclass
class TopLine:
    pipeline: str
    owner_id: int | None
    rows: list[Row]
    people_contacted: int = 0
    decks: list[Any] = field(default_factory=list)  # outcomes.Fact rows of new custom profiles and proposals

    @property
    def first_label(self) -> str:
        return "Enquiries added" if self.pipeline == "enquiry" else "Companies contacted"

    def _counts(self, rows: list[Row]) -> list[int]:
        return [sum(1 for r in rows if r.level >= lv) for lv in range(len(LEVELS))]

    @property
    def counts(self) -> list[int]:
        return self._counts(self.rows)

    @property
    def lost(self) -> int:
        return sum(1 for r in self.rows if r.lost)

    @property
    def steps(self) -> list[Step]:
        c = self.counts
        labels = (self.first_label, "Responded", "Meaningful engagement", "Leads", "Won")
        hints = ("", "any real reply", "a meeting held or pricing asked", "", "")
        return [Step(STEP_KEYS[i], labels[i], c[i], round(100 * c[i] / c[i - 1]) if i and c[i - 1] else None, hints[i])
                for i in range(len(LEVELS))]

    @property
    def drops(self) -> list[tuple[str, str, int]]:
        return [(k, label, sum(1 for r in self.rows if r.level == i)) for i, (k, label) in enumerate(DROPS.items())]

    def cells(self, rows: list[Row] | None = None) -> list[tuple[str, int, int | None]]:
        """SMA-274: (step key, count, % of the step before) for Added / contacted ... Won, then Lost."""
        rows = self.rows if rows is None else rows
        c = self._counts(rows)
        out = [(STEP_KEYS[i], c[i], round(100 * c[i] / c[i - 1]) if i and c[i - 1] else None) for i in range(len(LEVELS))]
        return out + [("lost", sum(1 for r in rows if r.lost), None)]

    def split(self, by: str) -> list[tuple[str, list[Row]]]:
        g: dict[str, list[Row]] = defaultdict(list)
        for r in self.rows:
            for name in (r.owner or "No owner",) if by == "owner" else [o.strip() for o in (r.offering or "No offering").split(",")]:
                g[name].append(r)
        return sorted(g.items(), key=lambda x: (-len(x[1]), x[0].lower()))

    def groups(self, by: str) -> list[tuple[str, list[int]]]:
        g: dict[str, list[Row]] = defaultdict(list)
        for r in self.rows:
            for name in (r.owner or "No owner",) if by == "owner" else [o.strip() for o in (r.offering or "No offering").split(",")]:
                g[name].append(r)
        return sorted(((n, self._counts(rs)) for n, rs in g.items()), key=lambda x: (-x[1][0], x[0].lower()))

    def select(self, step: str, *, by: str = "", val: str = "", stage: str = "", sort: str = "", desc: bool = False) -> tuple[list[Row], list[Row]]:
        """(the rows behind a number, those of them at the picked current stage, sorted)."""
        if step in STEP_KEYS:
            lv = STEP_KEYS.index(step)
            base = [r for r in self.rows if r.level >= lv]
        elif step in DROPS:
            lv = int(step[1])
            base = [r for r in self.rows if r.level == lv]
        elif step == "lost":
            base = [r for r in self.rows if r.lost]
        else:
            base = []
        if by == "owner" and val:
            base = [r for r in base if (r.owner or "No owner") == val]
        elif by == "offering" and val:
            base = [r for r in base if val in [o.strip() for o in (r.offering or "No offering").split(",")]]
        shown = [r for r in base if not stage or r.stage == stage]
        if sort in SORTS:
            key = {"progress": lambda r: r.level, "date": lambda r: r.date.timestamp() if r.date else 0.0}.get(
                sort, lambda r: str(getattr(r, sort) or "").lower())
            shown = sorted(shown, key=key, reverse=desc)  # type: ignore[arg-type]
        else:
            shown = sorted(shown, key=lambda r: (-r.level, r.company.lower()))
        return base, shown


def step_label(tl: TopLine, step: str) -> str:
    if step in STEP_KEYS:
        return tl.steps[STEP_KEYS.index(step)].label
    return DROPS.get(step) or {"lost": "Lost", "decks": "Profiles and proposals"}.get(step, step)


def _who(ev: StageEvent) -> str:
    if ev.trigger == "person":
        return ev.actor
    return f"{ev.trigger.title()} ({ev.actor})" if ev.actor not in ("system", "") else ev.trigger.title()


def build(db: Session, facts: list[Any], *, pipeline: str = "enquiry", owner_id: int | None = None) -> TopLine:
    from sales0.services.activity import touches
    from sales0.services.activity.outcomes import stage_now

    pipeline = pipeline if pipeline in PIPELINES else "enquiry"
    metric = "enquiries_added" if pipeline == "enquiry" else "outreach_companies"
    first: dict[str, Any] = {}
    for f in sorted((f for f in facts if f.metric == metric), key=lambda f: f.at):
        first.setdefault(f.company_key, f)
    # an enquiry that has no company yet may have one through its prospect
    company_of_prospect = dict(db.execute(select(Prospect.id, Prospect.company_id)).tuples().all())
    enquiry_company = {eid: cid for eid, cid in db.execute(select(Prospect.origin_enquiry_id, Prospect.company_id)
                                                           .where(Prospect.origin_enquiry_id.is_not(None), Prospect.company_id.is_not(None)))}
    owners = dict(db.execute(select(Company.id, Company.owner_member_id)).tuples().all())
    members = dict(db.execute(select(TeamMember.id, TeamMember.name)).tuples().all())

    def cid_of(f: Any) -> int | None:
        return f.company_id or (enquiry_company.get(f.enquiry_id) if f.enquiry_id else None)

    if owner_id is not None:
        first = {k: f for k, f in first.items() if cid_of(f) and owners.get(cid_of(f)) == owner_id}
    ids = {cid_of(f) for f in first.values()} - {None}

    def company(cid: int | None, pid: int | None) -> int | None:
        return cid or (company_of_prospect.get(pid) if pid else None)

    replied = {company(t.company_id, t.prospect_id) for t in touches.responses(db)}
    engaged = set(db.scalars(select(Meeting.company_id).where(Meeting.company_id.is_not(None))))
    for cid, pid in db.execute(select(ActivityEvent.company_id, ActivityEvent.prospect_id).where(
            ActivityEvent.event_type == "pricing_asked", ActivityEvent.confidence >= MIN_CONFIDENCE)):
        engaged.add(company(cid, pid))
    lead: set[int | None] = set()
    open_lead: set[int | None] = set()
    lost: set[int | None] = set()
    for cid, pid, stage, closed in db.execute(select(Lead.company_id, Lead.prospect_id, Lead.stage, Lead.closed_at)):
        c = company(cid, pid)
        lead.add(c)
        if stage in LOST:
            lost.add(c)
        elif closed is None:
            open_lead.add(c)
    won = set(db.scalars(select(StageEvent.company_id).where(StageEvent.entity == "customer", StageEvent.company_id.is_not(None))))
    won |= set(db.scalars(select(Client.company_id).where(Client.company_id.is_not(None))))
    won |= set(db.scalars(select(Company.id).where(Company.stage == "client")))
    lead |= set(db.scalars(select(StageEvent.company_id).where(StageEvent.entity == "lead", StageEvent.company_id.is_not(None))))
    # offerings, current stage and the last stage change of each company
    names = dict(db.execute(select(Offering.id, Offering.name)).tuples().all())
    offs: dict[int, set[str]] = defaultdict(set)
    if ids:
        for cid, oid in db.execute(select(CompanyOffering.company_id, CompanyOffering.offering_id).where(CompanyOffering.company_id.in_(ids))):
            offs[cid].add(names.get(oid, ""))
        for cid, oid in db.execute(select(Enquiry.company_id, Enquiry.offering_id).where(Enquiry.company_id.in_(ids), Enquiry.offering_id.is_not(None))):
            offs[cid].add(names.get(oid, ""))
    enquiry_off = {}
    eids = [f.enquiry_id for f in first.values() if f.enquiry_id]
    if eids:
        enquiry_off = {eid: names.get(oid, "") for eid, oid in db.execute(select(Enquiry.id, Enquiry.offering_id).where(Enquiry.id.in_(eids)))
                       if oid}
    last: dict[int, StageEvent] = {}
    if ids:
        for ev in db.scalars(select(StageEvent).where(StageEvent.company_id.in_(ids)).order_by(StageEvent.occurred_at, StageEvent.id)):
            last[ev.company_id] = ev  # type: ignore[index]
    now_stage = stage_now(db, ids)
    rows: list[Row] = []
    for key, f in first.items():
        cid = cid_of(f)
        level = 4 if cid in won else 3 if cid in lead else 2 if cid in engaged else 1 if cid in replied else 0
        if cid is None:
            level = 0
        off = ", ".join(sorted(o for o in offs.get(cid, set()) if o)) if cid else ""
        off = off or enquiry_off.get(f.enquiry_id, "")
        ev = last.get(cid) if cid else None
        rows.append(Row(
            key=key, company_id=cid, company=f.company, contact=f.person, offering=off, pipeline="Enquiry" if pipeline == "enquiry" else "Outreach",
            owner=members.get(owners.get(cid), "") if cid else "", stage=now_stage.get(cid, "Not in pipeline") if cid else "Enquiry, no company yet",
            level=level, lost=bool(cid in lost and cid not in won and cid not in open_lead),
            change=f"{(ev.from_stage or 'new').replace('_', ' ').capitalize()} → {ev.to_stage.replace('_', ' ').capitalize()}" if ev else "",
            previous=(ev.from_stage or "new").replace("_", " ").capitalize() if ev else "",
            date=ensure_utc(ev.occurred_at) if ev else f.at, moved_by=_who(ev) if ev else f.who, why=(ev.reason_text or "") if ev else f.why,
            href=f"/companies/{cid}" if cid else f.href,
        ))
    people = 0
    if pipeline == "outreach":
        keep = {r.company_id for r in rows}
        people = len({f.key for f in facts if f.metric == "outreach_started" and (owner_id is None or f.company_id in keep)})
    decks = sorted((f for f in facts if f.metric in ("custom_profiles", "proposals")), key=lambda f: f.at, reverse=True)
    return TopLine(pipeline, owner_id, rows, people, decks)


def owner_choices(db: Session) -> list[tuple[int, str]]:
    return [(i, n) for i, n in db.execute(select(TeamMember.id, TeamMember.name).order_by(TeamMember.name))]


__all__ = ["COLUMNS", "DROPS", "GROUP_BY", "LEVELS", "PIPELINES", "SORTS", "STEP_KEYS", "Row", "Step", "TopLine", "build", "owner_choices", "step_label"]
