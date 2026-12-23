"""SMA-210 / 211 / 214: who we reached out to and who answered, counted once.

Every record that shows contact (a first-contact stage move, the contact date on a prospect, a follow-up log, a follow-up
marked done, an email sent from sales0, an outbound message read from a note, an email read from a
team member's Gmail) is a *contact touch*; every record that
shows they answered (the response date on a prospect, a human reply to our email, an inbound reply / interest read from
a note, a lead opened, a meeting held) is a *response touch*. Auto-replies and bounces are never responses.

Each touch names its unit, so the same thing seen in several records counts once:

* enquiry sourcing counts **companies** (``company_key``),
* prospect outreach counts **people** (``person_key``: the contact, else the name at that company, else the prospect).

``firsts`` keeps the earliest touch per unit (over all time): a company contacted last month is not "contacted" again
this month because a follow-up was logged.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, time

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc
from sales0.config import get_settings
from sales0.db.models import (
    ActivityEvent, Company, Contact, FollowUp, FollowUpNote, Lead, Meeting, OutreachMessage, OutreachReply, Prospect, StageEvent,
)
from sales0.db.models.analytics import MIN_CONFIDENCE

RESPONSE_EVENTS = ("reply", "interest", "meeting_held")
CONTACT_EVENTS = ("first_outreach", "follow_up")


@dataclass(frozen=True)
class Touch:
    kind: str  # contact | response
    at: datetime
    company_id: int | None
    prospect_id: int | None
    contact_id: int | None
    person: str
    channel: str
    source: str  # what record it was read from (shown in the drill-down)

    @property
    def company_key(self) -> str:
        return f"c{self.company_id}" if self.company_id else f"p{self.prospect_id}"

    @property
    def person_key(self) -> str:
        if self.contact_id:
            return f"ct{self.contact_id}"
        name = " ".join(self.person.lower().split())
        return f"n{self.company_id or self.prospect_id}:{name}" if name else f"p{self.prospect_id or self.company_id}"


def _day(d) -> datetime:  # type: ignore[no-untyped-def]
    return datetime.combine(d, time(12, 0), tzinfo=get_settings().tz).astimezone(UTC)


class _People:
    def __init__(self, db: Session) -> None:
        self.prospects = {pid: (cid, contact) for pid, cid, contact in db.execute(select(Prospect.id, Prospect.company_id, Prospect.contact_id))}
        self.names = {i: n or "" for i, n in db.execute(select(Contact.id, Contact.full_name))}
        self.by_email: dict[str, tuple[int, int | None]] = {}
        for cid, email, company in db.execute(select(Contact.id, Contact.email, Contact.company_id).where(Contact.email.is_not(None),
                                                                                                         Contact.merged_into_id.is_(None))):
            self.by_email.setdefault((email or "").strip().lower(), (cid, company))
        self.merged = dict(db.execute(select(Contact.id, Contact.merged_into_id).where(Contact.merged_into_id.is_not(None))).tuples().all())

    def company(self, prospect_id: int | None, company_id: int | None = None) -> int | None:
        return company_id or (self.prospects.get(prospect_id, (None, None))[0] if prospect_id else None)

    def contact(self, contact_id: int | None) -> int | None:
        seen = 0
        while contact_id in self.merged and seen < 5:  # a merged duplicate counts as the person it was merged into
            contact_id, seen = self.merged[contact_id], seen + 1
        return contact_id

    def touch(self, kind: str, at: datetime, *, prospect_id: int | None, company_id: int | None = None, contact_id: int | None = None,
              person: str = "", channel: str = "", source: str = "") -> Touch:
        if contact_id is None and prospect_id and not person:  # no person named: the prospect's own contact
            contact_id = self.prospects.get(prospect_id, (None, None))[1]
        contact_id = self.contact(contact_id)
        return Touch(kind, ensure_utc(at), self.company(prospect_id, company_id), prospect_id, contact_id,
                     person or (self.names.get(contact_id, "") if contact_id else ""), channel or "", source)


def contacts(db: Session, people: _People | None = None) -> list[Touch]:
    p = people or _People(db)
    out: list[Touch] = []
    for pid, cid, at, ch in db.execute(select(StageEvent.prospect_id, StageEvent.company_id, StageEvent.occurred_at, StageEvent.channel).where(
            StageEvent.entity == "prospect", StageEvent.from_stage == "new", StageEvent.to_stage == "contacted")):
        out.append(p.touch("contact", at, prospect_id=pid, company_id=cid, channel=ch or "", source="Stage history: first contact"))
    # an estimated contact date (filled in for old rows) would put the contact in the wrong week: not counted
    for pid, at in db.execute(select(Prospect.id, Prospect.contacted_at).where(Prospect.contacted_at.is_not(None),
                                                                               Prospect.contacted_estimated.is_(False))):
        out.append(p.touch("contact", at, prospect_id=pid, source="Contact date on the prospect"))
    for pid, contact, name, on, how, mediums in db.execute(select(
            FollowUpNote.prospect_id, FollowUpNote.contact_id, FollowUpNote.contact_name, FollowUpNote.happened_on, FollowUpNote.how,
            FollowUpNote.mediums).where(FollowUpNote.prospect_id.is_not(None), FollowUpNote.how != "review")):
        ch = ((mediums or how or "").split(",") or [""])[0]
        out.append(p.touch("contact", _day(on), prospect_id=pid, contact_id=contact, person=name or "", channel=ch, source="Follow-up log"))
    for pid, lead_id, contact, at, ch in db.execute(select(FollowUp.prospect_id, FollowUp.lead_id, FollowUp.contact_id, FollowUp.done_at,
                                                         FollowUp.channel).where(FollowUp.done_at.is_not(None))):
        if pid is None and lead_id is not None:
            pid = db.scalar(select(Lead.prospect_id).where(Lead.id == lead_id))
        if pid is not None:
            out.append(p.touch("contact", at, prospect_id=pid, contact_id=contact, channel=ch or "", source="Follow-up done"))
    for pid, cid, to, at in db.execute(select(OutreachMessage.prospect_id, OutreachMessage.company_id, OutreachMessage.to_addrs,
                                              OutreachMessage.sent_at).where(OutreachMessage.state == "sent", OutreachMessage.sent_at.is_not(None))):
        if pid is None and cid is None:
            continue
        first = (to or "").split(",")[0].strip().lower()
        contact = p.by_email.get(first, (None, None))[0] if first else None
        out.append(p.touch("contact", at, prospect_id=pid, company_id=cid, contact_id=contact, channel="email", source="Email sent from sales0"))
    for pid, cid, contact, name, on, ch in db.execute(select(
            ActivityEvent.prospect_id, ActivityEvent.company_id, ActivityEvent.contact_id, ActivityEvent.contact_name, ActivityEvent.happened_on,
            ActivityEvent.channel).where(ActivityEvent.direction == "outbound", ActivityEvent.event_type.in_(CONTACT_EVENTS),
                                         ActivityEvent.confidence >= MIN_CONFIDENCE)):
        if pid is None and cid is None:
            continue
        out.append(p.touch("contact", _day(on), prospect_id=pid, company_id=cid, contact_id=contact, person=name or "", channel=ch,
                           source="Read from a follow-up or note"))
    out += _mail(db, p, "outbound")
    return out


def responses(db: Session, people: _People | None = None) -> list[Touch]:
    p = people or _People(db)
    out: list[Touch] = []
    for pid, at in db.execute(select(Prospect.id, Prospect.responded_at).where(Prospect.responded_at.is_not(None))):
        out.append(p.touch("response", at, prospect_id=pid, source="Response recorded on the prospect"))
    for pid, cid, frm, at in db.execute(select(OutreachMessage.prospect_id, OutreachMessage.company_id, OutreachReply.from_addr,
                                               OutreachReply.received_at).join(OutreachMessage, OutreachMessage.id == OutreachReply.message_id)
                                        .where(OutreachReply.kind == "human")):  # auto-replies and bounces are not responses
        if pid is None and cid is None:
            continue
        contact = p.by_email.get((frm or "").strip().lower(), (None, None))[0]
        out.append(p.touch("response", at, prospect_id=pid, company_id=cid, contact_id=contact, channel="email", source="Email reply"))
    for pid, cid, contact, name, on, ch in db.execute(select(
            ActivityEvent.prospect_id, ActivityEvent.company_id, ActivityEvent.contact_id, ActivityEvent.contact_name, ActivityEvent.happened_on,
            ActivityEvent.channel).where(ActivityEvent.direction == "inbound", ActivityEvent.event_type.in_(RESPONSE_EVENTS),
                                         ActivityEvent.confidence >= MIN_CONFIDENCE)):
        if pid is None and cid is None:
            continue
        out.append(p.touch("response", _day(on), prospect_id=pid, company_id=cid, contact_id=contact, person=name or "", channel=ch,
                           source="Read from a follow-up or note"))
    for pid, at in db.execute(select(Lead.prospect_id, Lead.opened_at).where(Lead.prospect_id.is_not(None), Lead.opened_at.is_not(None))):
        out.append(p.touch("response", at, prospect_id=pid, source="A lead was opened"))
    for cid, at in db.execute(select(Meeting.company_id, Meeting.held_at).where(Meeting.company_id.is_not(None))):
        out.append(p.touch("response", at, prospect_id=None, company_id=cid, source="Meeting held"))
    out += _mail(db, p, "inbound")
    return out


def _mail(db: Session, p: _People, direction: str) -> list[Touch]:
    """Emails read from team members' Gmail that are counted (exact contact, or confirmed by a person)."""
    from sales0.services.activity.mail_scan import counted

    kind, source = ("contact", "Email (Gmail)") if direction == "outbound" else ("response", "Email reply (Gmail)")
    return [p.touch(kind, at, prospect_id=pid, company_id=cid, contact_id=contact, channel="email", source=source)
            for d, pid, cid, contact, at in counted(db) if d == direction]


def firsts(touches: Iterable[Touch], *, by: str) -> dict[str, Touch]:
    """The earliest touch per unit (``by``: "company" or "person")."""
    out: dict[str, Touch] = {}
    for t in touches:
        k = t.company_key if by == "company" else t.person_key
        if k not in out or t.at < out[k].at:
            out[k] = t
    return out


def by_path(db: Session, outreach: Callable[[int | None, int | None], bool] | None = None) -> dict[str, dict[str, Touch]]:
    """The firsts of each metric: enquiry companies contacted / responded, and outreach people contacted.

    ``outreach(prospect_id, company_id)`` says whether a touch belongs to prospect outreach (a company we approached);
    by default the Metrics page's own rule."""
    if outreach is None:
        from sales0.services.activity.outcomes import _Ctx

        outreach = _Ctx(db).outreach
    people = _People(db)
    sent, answered = contacts(db, people), responses(db, people)
    return {
        "enquiries_contacted": firsts([t for t in sent if not outreach(t.prospect_id, t.company_id)], by="company"),
        "enquiries_responded": firsts([t for t in answered if not outreach(t.prospect_id, t.company_id)], by="company"),
        "outreach_started": firsts([t for t in sent if outreach(t.prospect_id, t.company_id)], by="person"),
        # SMA-269: outreach also counts the companies contacted, each once
        "outreach_companies": firsts([t for t in sent if outreach(t.prospect_id, t.company_id)], by="company"),
    }


def company_names(db: Session) -> dict[int, str]:
    return dict(db.execute(select(Company.id, Company.name)).tuples().all())


__all__ = ["Touch", "by_path", "company_names", "contacts", "firsts", "responses"]
