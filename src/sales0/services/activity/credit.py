"""SMA-268: per-person results - whose outreach is working and whose leads convert, per offering.

Credit is read from the records of what each person did, at the time they did it. The company's owner (which a later
reassignment changes) is never used, so a reassignment never moves credit.

* Contacted: the companies a person reached out to (an email sent from sales0, a follow-up log, a follow-up they marked
  done, a first contact they recorded, an email from their Gmail), each company once per person.
* Responded (each company once, at its first response): credited to whoever sent the LAST message before the reply.
  Others who messaged the company before the reply get an ASSIST, so nothing is counted twice.
* Lead: credited to the person who got that response (else whoever opened the lead).
* Won: credited to the lead's person, shown with who sourced the company.
* Sourced by: who added the prospect, or who accepted the enquiry that brought the company in.

Rates are compared within one offering only, and not below ``MIN_CONTACTED`` contacted.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, time

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc
from sales0.config import get_settings
from sales0.db.models import (
    Company, CompanyOffering, Enquiry, FollowUpNote, Offering, OutreachMessage, Prospect, StageEvent, TeamMember, TimelineEvent,
)
from sales0.db.models.analytics import MailTouch

MIN_CONTACTED = 20
CHANNELS = {"linkedin": "LinkedIn", "email": "Email", "whatsapp": "WhatsApp"}
LEAD_OPEN = ("qualified", "engaged", "on_hold")
NO_OFFERING = "No offering"


def channel_of(raw: str | None) -> str:
    ch = (raw or "").split(",")[0].strip().lower()
    if ch.startswith("linkedin"):
        return "linkedin"
    if ch in ("email", "mail", "gmail"):
        return "email"
    if ch.startswith("whatsapp"):
        return "whatsapp"
    if ch in ("call", "phone"):
        return "call"
    return ch or "other"


@dataclass(frozen=True)
class Sent:
    company_id: int
    member_id: int
    at: datetime
    channel: str


@dataclass
class Credit:
    """Per company: its first response and who gets the credit, fixed by the records of that moment."""

    responded_at: datetime | None = None
    response_by: int | None = None
    response_channel: str = ""
    assists: set[int] = field(default_factory=set)


def _day(d) -> datetime:  # type: ignore[no-untyped-def]
    return datetime.combine(d, time(12, 0), tzinfo=get_settings().tz).astimezone(UTC)


def sent_by_people(db: Session) -> list[Sent]:
    company_of = dict(db.execute(select(Prospect.id, Prospect.company_id)).tuples().all())
    out: list[Sent] = []

    def add(cid: int | None, pid: int | None, mid: int | None, at: datetime | None, ch: str | None) -> None:
        cid = cid or (company_of.get(pid) if pid else None)
        if cid and mid and at:
            out.append(Sent(cid, mid, ensure_utc(at), channel_of(ch)))

    for pid, cid, mid, at in db.execute(select(OutreachMessage.prospect_id, OutreachMessage.company_id, OutreachMessage.member_id,
                                               OutreachMessage.sent_at).where(OutreachMessage.state == "sent")):
        add(cid, pid, mid, at, "email")
    for pid, cid, mid, on, how, mediums in db.execute(select(FollowUpNote.prospect_id, FollowUpNote.company_id, FollowUpNote.actor_member_id,
                                                             FollowUpNote.happened_on, FollowUpNote.how, FollowUpNote.mediums)
                                                      .where(FollowUpNote.how != "review")):
        add(cid, pid, mid, _day(on), mediums or how)
    for pid, cid, mid, at, data in db.execute(select(TimelineEvent.prospect_id, TimelineEvent.company_id, TimelineEvent.actor_member_id,
                                                     TimelineEvent.occurred_at, TimelineEvent.data)
                                              .where(TimelineEvent.kind == "follow_up_done", TimelineEvent.actor_member_id.is_not(None))):
        d = data if isinstance(data, dict) else {}
        if not d.get("auto"):  # the automatic "earlier reminders are done too" are nobody's message
            add(cid, pid, mid, at, d.get("channel"))
    for pid, cid, mid, at, ch in db.execute(select(StageEvent.prospect_id, StageEvent.company_id, StageEvent.actor_member_id,
                                                   StageEvent.occurred_at, StageEvent.channel).where(
            StageEvent.entity == "prospect", StageEvent.from_stage == "new", StageEvent.to_stage == "contacted",
            StageEvent.actor_member_id.is_not(None))):
        add(cid, pid, mid, at, ch)
    for pid, cid, mid, at in db.execute(select(MailTouch.prospect_id, MailTouch.company_id, MailTouch.member_id, MailTouch.happened_at)
                                        .where(MailTouch.status == "counted", MailTouch.direction == "outbound")):
        add(cid, pid, mid, at, "email")
    return sorted(out, key=lambda s: s.at)


def credits(db: Session, sent: list[Sent]) -> dict[int, Credit]:
    from sales0.services.activity import touches

    first: dict[int, datetime] = {}
    for t in touches.responses(db):
        if t.company_id and (t.company_id not in first or t.at < first[t.company_id]):
            first[t.company_id] = t.at
    by_company: dict[int, list[Sent]] = defaultdict(list)
    for s in sent:
        by_company[s.company_id].append(s)
    out: dict[int, Credit] = {}
    for cid, at in first.items():
        before = [s for s in by_company.get(cid, []) if s.at <= at]
        c = Credit(responded_at=at)
        if before:
            last = before[-1]
            c.response_by, c.response_channel = last.member_id, last.channel
            c.assists = {s.member_id for s in before} - {last.member_id}
        out[cid] = c
    return out


def sourced_by(db: Session) -> dict[int, int]:
    """company -> who brought it in: the earliest prospect added by a person, or enquiry accepted by one."""
    company_of = dict(db.execute(select(Prospect.id, Prospect.company_id)).tuples().all())
    seen: dict[int, tuple[datetime, int]] = {}

    def offer(cid: int | None, mid: int | None, at: datetime) -> None:
        if cid and mid and (cid not in seen or ensure_utc(at) < seen[cid][0]):
            seen[cid] = (ensure_utc(at), mid)

    for sid, mid, at in db.execute(select(TimelineEvent.subject_id, TimelineEvent.actor_member_id, TimelineEvent.occurred_at).where(
            TimelineEvent.subject_type == "prospect", TimelineEvent.kind == "created", TimelineEvent.actor_member_id.is_not(None))):
        offer(company_of.get(sid), mid, at)
    for cid, eid, mid, at in db.execute(select(StageEvent.company_id, StageEvent.enquiry_id, StageEvent.actor_member_id, StageEvent.occurred_at)
                                        .where(StageEvent.entity == "enquiry", StageEvent.to_stage == "accepted",
                                               StageEvent.actor_member_id.is_not(None))):
        if cid is None and eid is not None:
            cid = db.scalar(select(Enquiry.company_id).where(Enquiry.id == eid))
        offer(cid, mid, at)
    return {cid: mid for cid, (_at, mid) in seen.items()}


def offerings_of(db: Session) -> dict[int, set[str]]:
    names = dict(db.execute(select(Offering.id, Offering.name)).tuples().all())
    out: dict[int, set[str]] = defaultdict(set)
    for cid, oid in db.execute(select(CompanyOffering.company_id, CompanyOffering.offering_id)):
        if oid in names:
            out[cid].add(names[oid])
    for cid, oid in db.execute(select(Enquiry.company_id, Enquiry.offering_id).where(Enquiry.company_id.is_not(None),
                                                                                       Enquiry.offering_id.is_not(None))):
        if oid in names:
            out[cid].add(names[oid])
    return out


# ----------------------------------------------------------------------------- the table
@dataclass
class Row:
    member_id: int | None
    name: str
    offering: str
    contacted: set[int] = field(default_factory=set)
    responded: set[int] = field(default_factory=set)
    assists: set[int] = field(default_factory=set)
    leads: set[int] = field(default_factory=set)
    won: set[int] = field(default_factory=set)

    @property
    def comparable(self) -> bool:
        return len(self.contacted) >= MIN_CONTACTED

    @staticmethod
    def _pct(a: int, b: int) -> int | None:
        return round(100 * a / b) if b else None

    @property
    def response_rate(self) -> int | None:
        return self._pct(len(self.responded), len(self.contacted)) if self.comparable else None

    @property
    def lead_rate(self) -> int | None:
        return self._pct(len(self.leads), len(self.responded)) if self.comparable else None

    @property
    def win_rate(self) -> int | None:
        return self._pct(len(self.won), len(self.leads)) if self.comparable else None


@dataclass
class Win:
    company_id: int
    company: str
    at: datetime
    converted_by: str
    sourced_by: str


@dataclass
class Results:
    channel: str
    by_offering: list[tuple[str, list[Row]]]  # rates compared only inside one offering
    totals: list[Row]  # across offerings: counts only
    wins: list[Win]


def build(db: Session, start: datetime, end: datetime, *, channel: str = "") -> Results:
    channel = channel if channel in CHANNELS else ""
    names = dict(db.execute(select(TeamMember.id, TeamMember.name)).tuples().all())
    companies = dict(db.execute(select(Company.id, Company.name)).tuples().all())
    sent = sent_by_people(db)
    credit = credits(db, sent)
    offers = offerings_of(db)
    source = sourced_by(db)

    def ok(ch: str) -> bool:
        return not channel or ch == channel

    def inside(at: datetime | None) -> bool:
        return at is not None and start <= ensure_utc(at) < end

    rows: dict[tuple[int | None, str], Row] = {}
    totals: dict[int | None, Row] = {}

    def bump(mid: int | None, cid: int, what: str) -> None:
        for off in sorted(offers.get(cid) or {NO_OFFERING}):
            key = (mid, off)
            if key not in rows:
                rows[key] = Row(mid, names.get(mid, "Nobody signed in") if mid else "Nobody signed in", off)
            getattr(rows[key], what).add(cid)
        if mid not in totals:
            totals[mid] = Row(mid, names.get(mid, "Nobody signed in") if mid else "Nobody signed in", "All offerings")
        getattr(totals[mid], what).add(cid)

    for s in sent:
        if inside(s.at) and ok(s.channel):
            bump(s.member_id, s.company_id, "contacted")
    for cid, c in credit.items():
        if inside(c.responded_at) and c.response_by is not None and ok(c.response_channel):
            bump(c.response_by, cid, "responded")
            for a in c.assists:
                bump(a, cid, "assists")
    lead_by: dict[int, list[tuple[datetime, int | None, str]]] = defaultdict(list)  # company -> [(opened, person, channel)]
    company_of = dict(db.execute(select(Prospect.id, Prospect.company_id)).tuples().all())
    for cid, pid, mid, at in db.execute(select(StageEvent.company_id, StageEvent.prospect_id, StageEvent.actor_member_id, StageEvent.occurred_at)
                                        .where(StageEvent.entity == "lead", StageEvent.from_stage.is_(None),
                                               StageEvent.to_stage.in_(LEAD_OPEN)).order_by(StageEvent.occurred_at)):
        cid = cid or company_of.get(pid)
        if cid is None:
            continue
        c = credit.get(cid)
        if c is not None and c.response_by is not None and c.responded_at is not None and c.responded_at <= ensure_utc(at):
            person, ch = c.response_by, c.response_channel
        else:
            person, ch = mid, ""
        lead_by[cid].append((ensure_utc(at), person, ch))
        if inside(at) and person is not None and ok(ch):
            bump(person, cid, "leads")
    wins: list[Win] = []
    for cid, pid, mid, at in db.execute(select(StageEvent.company_id, StageEvent.prospect_id, StageEvent.actor_member_id, StageEvent.occurred_at)
                                        .where(StageEvent.entity == "customer").order_by(StageEvent.occurred_at)):
        cid = cid or company_of.get(pid)
        if cid is None or not inside(at):
            continue
        earlier = [x for x in lead_by.get(cid, []) if x[0] <= ensure_utc(at)]
        person, ch = (earlier[-1][1], earlier[-1][2]) if earlier else (mid, "")
        if person is None or not ok(ch):
            continue
        bump(person, cid, "won")
        if any(w.company_id == cid for w in wins):
            continue
        src = source.get(cid)
        wins.append(Win(cid, companies.get(cid, f"Company {cid}"), ensure_utc(at), names.get(person, "?"),
                        names.get(src, "unknown") if src else "unknown"))

    def order(r: Row) -> tuple:
        return (-(r.response_rate if r.response_rate is not None else -1), -len(r.contacted), r.name.lower())

    by_off: dict[str, list[Row]] = defaultdict(list)
    for (mid, off), r in rows.items():
        if mid is not None:
            by_off[off].append(r)
    blocks = [(off, sorted(rs, key=order)) for off, rs in sorted(by_off.items(), key=lambda kv: (kv[0] == NO_OFFERING, kv[0].lower()))]
    tot = sorted((r for mid, r in totals.items() if mid is not None), key=lambda r: (-len(r.contacted), r.name.lower()))
    return Results(channel, blocks, tot, sorted(wins, key=lambda w: w.at, reverse=True))


__all__ = ["CHANNELS", "MIN_CONTACTED", "Results", "Row", "Win", "build", "channel_of", "credits", "sent_by_people", "sourced_by"]
