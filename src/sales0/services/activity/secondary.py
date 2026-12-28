"""SMA-145: the secondary (activity) metrics, week by week and apart from the main results, each against its weekly target.

Every count comes from records sales0 already keeps, so nothing has to be typed twice:

* enquiries added: relevant enquiries found by LinkedIn runs / added by hand (LinkedIn outreach)
* enquiries contacted: the stage history (first contact, first follow-up, final follow-up or close) and what the
  follow-ups and notes say (WhatsApp messages, calls), plus logged meetings and pricing asked
* community: profiles newly tracked, discovery / watch runs started
* research: outreach prospects added (companies we approach) and the people added at them
* LinkedIn: connection requests, messages and yeses, read from the follow-ups / notes (channel LinkedIn)

A week is Monday to Sunday in the team's timezone. Targets are weekly (``app_meta`` ``secondary_target.<key>``); the
defaults are the team sheet's.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime, time

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc, utcnow
from sales0.config import get_settings
from sales0.db.models import (
    ActivityEvent, AppMeta, Contact, ContactLinkedInConnection, Enquiry, Meeting, Prospect, ScrapeRun, StageEvent, TimelineEvent,
)
from sales0.db.models.analytics import MIN_CONFIDENCE
from sales0.errors import DomainError
from sales0.services.metrics.compute import relevant_clause
from sales0.services.metrics.weeks import Bucketer, Week, last_weeks

TARGET_PREFIX = "secondary_target."
Side = Callable[[int | None, int | None], bool]  # (prospect_id, company_id) -> on this side (enquiry / outreach)
DEFAULT_WEEKS = 4
WEEK_CHOICES = (4, 8, 12)


@dataclass(frozen=True)
class Def:
    key: str
    group: str
    label: str
    target: float | None
    source: str


DEFS: tuple[Def, ...] = (
    Def("enq_linkedin_scraping", "Enquiries added", "LinkedIn scraping", 15, "Relevant enquiries found by LinkedIn runs"),
    Def("enq_linkedin_outreach", "Enquiries added", "LinkedIn outreach", 5, "Enquiries added by hand (from our LinkedIn outreach)"),
    # SMA-210: "Enquiries contacted" lives here: companies we reached out to, each once (not only once they replied)
    Def("first_contact", "Enquiries contacted", "Enquiries contacted", 25,
        "Companies we reached out to, each once: first contacts, follow-up logs, emails sent, notes (not prospect outreach)"),
    Def("first_follow_up", "Enquiries contacted", "First follow-up", 20, "Enquiry companies moved to Follow-up (stage history)"),
    Def("final_or_closed", "Enquiries contacted", "Final follow-up or closure", None,
        "Enquiry companies moved to Final follow-up, or closed (stage history)"),
    Def("whatsapp_sent", "Enquiries contacted", "WhatsApp messages sent", None, "Follow-ups and notes on WhatsApp to enquiry companies, sent by us"),
    Def("calls_made", "Enquiries contacted", "Calls made", None, "Follow-ups and notes that were calls we made to enquiry companies"),
    Def("meeting_or_pricing", "Enquiries contacted", "Meeting or pricing fixed", 4,
        "Meetings logged with enquiry companies, and enquiry companies that asked for pricing"),
    # SMA-269: prospect outreach (companies we approached) is counted here, never in the enquiry rows above
    Def("out_companies", "Prospect outreach", "Companies contacted", None, "Companies we approached, each once (first contact)"),
    Def("out_people", "Prospect outreach", "People contacted", None, "People at those companies, each once (first contact)"),
    Def("out_follow_up", "Prospect outreach", "First follow-up", None, "Outreach companies moved to Follow-up (stage history)"),
    Def("out_whatsapp", "Prospect outreach", "WhatsApp messages sent", None, "Follow-ups and notes on WhatsApp to outreach companies"),
    Def("out_calls", "Prospect outreach", "Calls made", None, "Calls we made to outreach companies"),
    Def("out_meeting_or_pricing", "Prospect outreach", "Meeting or pricing fixed", None,
        "Meetings logged with outreach companies, and outreach companies that asked for pricing"),
    Def("people_tracked", "Community", "People being tracked", 4, "LinkedIn profiles newly tracked"),
    Def("runs", "Community", "Number of runs", 20, "Discovery and profile-watch runs started"),
    Def("prospects_found", "Research", "Prospects found", 40, "Companies added to approach (not from an enquiry)"),
    Def("contacts_found", "Research", "Contacts from prospects found", 30, "People added at those companies"),
    Def("li_connections_added", "LinkedIn", "Connections added", 30,
        "Team members who ticked \"Connected on LinkedIn\" for a person on the company page, by the day (each teammate's connection counts; a request or InMail alone does not)"),
    Def("li_messaged", "LinkedIn", "Connections messaged", 15, "LinkedIn messages sent after connecting"),
    Def("li_said_yes", "LinkedIn", "Connections who said yes", 5, "LinkedIn replies showing interest"),
)
DEF_BY_KEY = {d.key: d for d in DEFS}
GROUPS = tuple(dict.fromkeys(d.group for d in DEFS))


@dataclass
class Row:
    key: str
    group: str
    label: str
    source: str
    target: float | None
    counts: list[int]  # one per week, oldest first

    @property
    def this_week(self) -> int:
        return self.counts[-1] if self.counts else 0

    @property
    def pct(self) -> int | None:
        return round(100 * self.this_week / self.target) if self.target else None


@dataclass
class Secondary:
    weeks: list[Week]
    rows: list[Row]

    def in_group(self, group: str) -> list[Row]:
        return [r for r in self.rows if r.group == group]


# ------------------------------------------------------------------------------------------------ targets
def targets(db: Session) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for d in DEFS:
        row = db.get(AppMeta, TARGET_PREFIX + d.key)
        if row is None:
            out[d.key] = d.target
            continue
        try:
            out[d.key] = None if row.value in ("", "none") else float(row.value)
        except ValueError:
            out[d.key] = d.target
    return out


def set_target(db: Session, key: str, per_week: float | None) -> None:
    if key not in DEF_BY_KEY:
        raise DomainError("target_invalid", "That metric does not exist.", 400)
    if per_week is not None and not 0 <= per_week <= 100000:
        raise DomainError("value_invalid", "Enter a weekly target between 0 and 100000.", 400)
    row = db.get(AppMeta, TARGET_PREFIX + key)
    value = "none" if per_week is None else f"{per_week:g}"
    if row is None:
        db.add(AppMeta(key=TARGET_PREFIX + key, value=value))
    else:
        row.value = value
    db.flush()


# ------------------------------------------------------------------------------------------------ counting
def _at_day(d) -> datetime:  # type: ignore[no-untyped-def]
    return datetime.combine(d, time(12, 0), tzinfo=get_settings().tz).astimezone(UTC)


def _activity(db: Session, lo: datetime, hi: datetime, *, channel: str | None = None, direction: str | None = None,
              types: Iterable[str] | None = None, side: Side | None = None) -> list[tuple[object, datetime]]:
    tz = get_settings().tz
    stmt = select(ActivityEvent.source, ActivityEvent.source_id, ActivityEvent.happened_on, ActivityEvent.prospect_id,
                  ActivityEvent.company_id).where(
        ActivityEvent.happened_on >= lo.astimezone(tz).date(), ActivityEvent.happened_on <= hi.astimezone(tz).date(),
        ActivityEvent.confidence >= MIN_CONFIDENCE)
    if channel:
        stmt = stmt.where(ActivityEvent.channel == channel)
    if direction:
        stmt = stmt.where(ActivityEvent.direction == direction)
    if types is not None:
        stmt = stmt.where(ActivityEvent.event_type.in_(tuple(types)))
    # one per note: a note that mentions two follow-ups on WhatsApp is still one message logged
    return [((src, sid), _at_day(on)) for src, sid, on, pid, cid in db.execute(stmt) if side is None or side(pid, cid)]


def _first_contacts(db: Session, lo: datetime, hi: datetime, channel: str | None = None, side: Side | None = None) -> list[tuple[object, datetime]]:
    stmt = select(StageEvent.company_id, StageEvent.prospect_id, StageEvent.occurred_at, StageEvent.channel).where(
        StageEvent.entity == "prospect", StageEvent.from_stage == "new", StageEvent.to_stage == "contacted",
        StageEvent.occurred_at >= lo, StageEvent.occurred_at < hi)
    out = []
    for cid, pid, at, ch in db.execute(stmt):
        if channel and not (ch or "").lower().startswith(channel):
            continue
        if side is not None and not side(pid, cid):
            continue
        out.append((cid or f"p{pid}", ensure_utc(at)))
    return out


def _firsts(db: Session, lo: datetime, hi: datetime, metric: str, cache: dict) -> list[tuple[object, datetime]]:
    from sales0.services.activity import touches

    if "firsts" not in cache:
        cache["firsts"] = touches.by_path(db)
    return [(k, t.at) for k, t in cache["firsts"][metric].items() if lo <= t.at < hi]


def _counters(db: Session, lo: datetime, hi: datetime, cache: dict | None = None) -> dict[str, Callable[[], Iterable[tuple[object, datetime]]]]:
    """SMA-269: enquiry sourcing and prospect outreach are counted apart; an outreach touch never adds to an enquiry row."""
    from sales0.services.activity.outcomes import _Ctx

    cache = {} if cache is None else cache
    if "ctx" not in cache:
        cache["ctx"] = _Ctx(db)
    is_out: Side = cache["ctx"].outreach

    def is_enq(pid: int | None, cid: int | None) -> bool:
        return not is_out(pid, cid)

    def enquiries(origin: str) -> Iterable[tuple[object, datetime]]:
        return [(eid, ensure_utc(at)) for eid, at in db.execute(
            select(Enquiry.id, Enquiry.date_added).where(relevant_clause(), Enquiry.origin == origin,
                                                         Enquiry.date_added >= lo, Enquiry.date_added < hi))]

    def stages(entity: str, to: tuple[str, ...], side: Side) -> Iterable[tuple[object, datetime]]:
        return [(cid or f"x{eid}", ensure_utc(at)) for cid, eid, pid, ent, at in db.execute(
            select(StageEvent.company_id, StageEvent.entity_id, StageEvent.prospect_id, StageEvent.entity, StageEvent.occurred_at).where(
                StageEvent.entity.in_((entity,) if entity != "*" else ("prospect", "enquiry", "company")),
                StageEvent.to_stage.in_(to), StageEvent.occurred_at >= lo, StageEvent.occurred_at < hi))
            if (ent == "enquiry" and side is is_enq) or (ent != "enquiry" and side(pid, cid))]

    def meeting_or_pricing(side: Side) -> Iterable[tuple[object, datetime]]:
        held = [(f"m{mid}", ensure_utc(at)) for mid, cid, at in db.execute(
            select(Meeting.id, Meeting.company_id, Meeting.held_at).where(Meeting.held_at >= lo, Meeting.held_at < hi)) if side(None, cid)]
        tz = get_settings().tz
        pricing = [(f"c{cid}", _at_day(on)) for cid, pid, on in db.execute(
            select(ActivityEvent.company_id, ActivityEvent.prospect_id, ActivityEvent.happened_on).where(
                ActivityEvent.event_type == "pricing_asked", ActivityEvent.confidence >= MIN_CONFIDENCE,
                ActivityEvent.happened_on >= lo.astimezone(tz).date(), ActivityEvent.happened_on <= hi.astimezone(tz).date()))
            if side(pid, cid)]
        return held + pricing

    def tracked() -> Iterable[tuple[object, datetime]]:
        return [(sid, ensure_utc(at)) for sid, at, data in db.execute(
            select(TimelineEvent.subject_id, TimelineEvent.occurred_at, TimelineEvent.data).where(
                TimelineEvent.kind == "tracked_changed", TimelineEvent.occurred_at >= lo, TimelineEvent.occurred_at < hi))
            if (data or {}).get("tracked") is True]

    def runs() -> Iterable[tuple[object, datetime]]:
        return [(rid, ensure_utc(at)) for rid, at in db.execute(
            select(ScrapeRun.id, ScrapeRun.started_at).where(ScrapeRun.started_at >= lo, ScrapeRun.started_at < hi))]

    def outreach_prospects() -> Iterable[tuple[object, datetime]]:
        return [(cid or f"p{pid}", ensure_utc(at)) for pid, cid, at in db.execute(
            select(Prospect.id, Prospect.company_id, Prospect.created_at).where(
                Prospect.origin_enquiry_id.is_(None), Prospect.source != "enquiry",
                Prospect.created_at >= lo, Prospect.created_at < hi))]

    def outreach_contacts() -> Iterable[tuple[object, datetime]]:
        companies = select(Prospect.company_id).where(Prospect.origin_enquiry_id.is_(None), Prospect.source != "enquiry",
                                                      Prospect.company_id.is_not(None))
        return [(cid, ensure_utc(at)) for cid, at in db.execute(
            select(Contact.id, Contact.created_at).where(Contact.company_id.in_(companies), Contact.merged_into_id.is_(None),
                                                         Contact.full_name.is_not(None), Contact.created_at >= lo,
                                                         Contact.created_at < hi))]

    return {
        "enq_linkedin_scraping": lambda: enquiries("discovery"),
        "enq_linkedin_outreach": lambda: enquiries("manual"),
        "first_contact": lambda: _firsts(db, lo, hi, "enquiries_contacted", cache),
        "first_follow_up": lambda: stages("prospect", ("follow_up",), is_enq),
        "final_or_closed": lambda: stages("*", ("final_follow_up", "closed", "discarded", "lost", "no_response"), is_enq),
        "whatsapp_sent": lambda: _activity(db, lo, hi, channel="whatsapp", direction="outbound", side=is_enq)
        + _first_contacts(db, lo, hi, "whatsapp", is_enq),
        "calls_made": lambda: _activity(db, lo, hi, channel="call", direction="outbound", side=is_enq)
        + _first_contacts(db, lo, hi, "call", is_enq),
        "meeting_or_pricing": lambda: meeting_or_pricing(is_enq),
        # SMA-269: prospect outreach, apart
        "out_companies": lambda: _firsts(db, lo, hi, "outreach_companies", cache),
        "out_people": lambda: _firsts(db, lo, hi, "outreach_started", cache),
        "out_follow_up": lambda: stages("prospect", ("follow_up",), is_out),
        "out_whatsapp": lambda: _activity(db, lo, hi, channel="whatsapp", direction="outbound", side=is_out)
        + _first_contacts(db, lo, hi, "whatsapp", is_out),
        "out_calls": lambda: _activity(db, lo, hi, channel="call", direction="outbound", side=is_out)
        + _first_contacts(db, lo, hi, "call", is_out),
        "out_meeting_or_pricing": lambda: meeting_or_pricing(is_out),
        "people_tracked": tracked,
        "runs": runs,
        "prospects_found": outreach_prospects,
        "contacts_found": outreach_contacts,
        # SMA-208: each teammate's new connection counts (a person two teammates connect with is two connections)
        "li_connections_added": lambda: [((cid, mid), ensure_utc(at)) for cid, mid, at in db.execute(
            select(ContactLinkedInConnection.contact_id, ContactLinkedInConnection.member_id, ContactLinkedInConnection.connected_at)
            .join(Contact, Contact.id == ContactLinkedInConnection.contact_id).where(
                Contact.merged_into_id.is_(None), ContactLinkedInConnection.connected_at >= lo, ContactLinkedInConnection.connected_at < hi))],
        "li_messaged": lambda: _activity(db, lo, hi, channel="linkedin", direction="outbound", types=("follow_up",)),
        "li_said_yes": lambda: _activity(db, lo, hi, channel="linkedin", direction="inbound", types=("reply", "interest")),
    }


def build(db: Session, *, n_weeks: int = DEFAULT_WEEKS, now: datetime | None = None, last_monday: date | None = None) -> Secondary:
    """``last_monday``: end with that week (SMA-274: the Metrics page shows complete weeks only); else end with the current one."""
    from sales0.services import activity
    from sales0.services.metrics.weeks import week_for_date, weeks_ending

    activity.sync(db)  # the stage history follows the timeline before anything is counted
    n_weeks = n_weeks if n_weeks in WEEK_CHOICES else DEFAULT_WEEKS
    tz = get_settings().tz
    weeks = (weeks_ending(week_for_date(last_monday, tz), tz, n_weeks) if last_monday
             else last_weeks(ensure_utc(now or utcnow()), tz, n_weeks))
    b = Bucketer(weeks)
    counters = _counters(db, b.lo, b.hi)
    tg = targets(db)
    rows = [Row(d.key, d.group, d.label, d.source, tg.get(d.key), b.distinct(list(counters[d.key]())))  # type: ignore[arg-type]
            for d in DEFS]
    return Secondary(weeks, rows)


__all__ = ["DEFS", "GROUPS", "WEEK_CHOICES", "Row", "Secondary", "build", "set_target", "targets"]
