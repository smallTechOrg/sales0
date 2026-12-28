"""SMA-69: the Metrics page's numbers, in funnel order, built from named records so every number can be opened.

Everything is a list of :class:`Fact` rows (one per enquiry / stage change / activity event, each naming its company and
person, the stage from and to, the date, who moved it, why, and a link). A tile counts the facts of its metric (events)
and their distinct companies; its drill-down lists them. The funnel, the breakdowns, the closed reasons and the targets
are computed from the same facts, so they agree with each other and with the drill-downs.

Definitions (SMA-69): Contacted = any first outreach attempt in any channel; Lead = they replied with interest, got on
a call or started a chat (a lead was opened); Closed = we stopped pursuing it, for any reason (for leads: Lost);
Won = a lead became a customer. Targets exist for enquiries, prospects and won only.
"""

from __future__ import annotations

import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc, utcnow
from sales0.config import get_settings
from sales0.db.models import (
    ActivityEvent, AppMeta, Client, Company, CompanyOffering, Contact, Deck, Enquiry, EnquiryKeywordHit, FollowUpNote, Keyword, Lead,
    Meeting, MeetingPerson, Prospect, SeenPost, StageEvent, TimelineEvent,
)
from sales0.db.models.analytics import ACTIVITY_TYPE_LABELS, CLOSE_CATEGORY_LABELS, MIN_CONFIDENCE
from sales0.db.models.enums_crm import ENQUIRY_CATEGORY_LABELS
from sales0.services.activity.reasons import categorize
from sales0.services.metrics.compute import relevant_clause

PERIODS: dict[str, tuple[str, int | None]] = {
    "1w": ("Last 7 days", 7),  # SMA-144
    "4w": ("Last 4 weeks", 28), "month": ("This month", None), "8w": ("Last 8 weeks", 56), "13w": ("Last quarter", 91),
}
DEFAULT_PERIOD = "4w"
# SMA-274: complete Monday-to-Sunday weeks ("wk0" = the latest complete week, "wk1" the one before ...); the page default
WEEK_PREFIX = "wk"
WEEK_CHOICES = 12
PAGE_DEFAULT = "wk0"
CUSTOM = "custom"  # SMA-144: a start and an end date picked from the calendar
MAX_CUSTOM_DAYS = 731
LOW_N = 20  # rows with fewer enquiries than this are flagged: a small sample is not a trend
TARGET_KEYS = ("enquiries", "prospects", "won")
TARGET_LABELS = {"enquiries": "Enquiries", "prospects": "Prospects", "won": "Won"}
TARGET_DEFAULTS = {"enquiries": 25.0, "prospects": 40.0, "won": None}  # per week; the team sheet's weekly targets
TARGET_PREFIX = "outcomes_target."
LEAD_OPEN = ("qualified", "engaged", "on_hold")
CLOSED = ("closed", "discarded", "lost", "no_response")

METRICS: dict[str, tuple[str, str, str]] = {
    # key: (label, group, where the number comes from)
    "enquiries_added": ("Enquiries added", "Enquiries", "Enquiry records: LinkedIn runs and the ones added by hand"),
    "enquiries_qualified": ("Qualified enquiries", "Enquiries", "Enquiry review history: accepted"),
    # SMA-210: a reply came in (each company once); "Enquiries contacted" is a secondary metric (the weekly table)
    "enquiries_responded": ("Enquiries responded", "Enquiries", "Replies to our emails, responses logged, leads opened and meetings; each company once"),
    "enquiries_closed": ("Enquiries closed", "Enquiries", "Discards, closes and lost / no response, with their reasons"),
    "meetings": ("Meetings held", "Enquiries", "Meetings logged with enquiry companies (a proposed or mentioned meeting does not count)"),
    # SMA-215: decks uploaded as a custom profile / proposal, each once, in the period of their date of creation
    "custom_profiles": ("New custom profiles", "Enquiries", "Decks uploaded as a custom profile, by their date of creation; each once"),
    "proposals": ("New proposals", "Enquiries", "Decks uploaded as a proposal, by their date of creation; each once"),
    "pricing": ("Pricing asked", "Enquiries", "Enquiry companies that asked for pricing (follow-ups and notes, read in the background)"),
    # SMA-211 / 269: companies and people contacted at companies we approached, each once (never mixed into the enquiry numbers)
    "outreach_companies": ("Companies contacted", "Prospect outreach", "Companies we approached, each company once: first contacts, follow-up logs, emails, notes"),
    "outreach_started": ("People contacted", "Prospect outreach", "People contacted at companies we approached, each person once: first contacts, follow-up logs, emails, notes"),
    "outreach_meetings": ("Meetings held", "Prospect outreach", "Meetings logged with companies we approached"),
    "outreach_pricing": ("Pricing asked", "Prospect outreach", "Companies we approached that asked for pricing (follow-ups and notes, read in the background)"),
    "outreach_contacts_closed": ("Outreach contacts closed", "Prospect outreach", "People who said no or did not respond, or whose prospect closed"),
    "outreach_closed": ("Prospect outreach closed", "Prospect outreach", "Stage history: outreach prospects closed"),
    "converted_lead": ("Converted to lead", "Conversion", "Stage history: a lead was opened"),
    "converted_customer": ("Converted to customer", "Conversion", "Stage history: a customer was created (Won)"),
    "lead_engaged": ("Engaged", "Leads by stage", "Stage history: leads moved to Engaged"),
    "lead_lost": ("Lost", "Leads by stage", "Stage history: leads closed as Lost or No response"),
}
GROUPS = ("Enquiries", "Prospect outreach", "Conversion", "Leads by stage")
# SMA-274: shown in the top line instead (Meaningful engagement; Profiles and proposals as one number of decks)
TOPLINE_TILES = ("meetings", "pricing", "outreach_meetings", "outreach_pricing", "custom_profiles", "proposals")
PEOPLE_METRICS = ("outreach_started", "outreach_contacts_closed")  # SMA-214: prospect outreach counts people; the rest companies
# counted for the funnel and the drill-downs, shown in the weekly table rather than as a tile
EXTRA_METRICS = {"enquiries_contacted": ("Enquiries contacted", "Companies we reached out to, each once")}
# SMA-100: meetings are counted from the logged meetings only, never read from a note or message
ACTIVITY_METRIC = {"pricing_asked": "pricing"}
DECK_METRICS = {"custom_profile": "custom_profiles", "proposal": "proposals"}  # SMA-215: counted from the decks, never from notes


@dataclass
class Fact:
    metric: str
    at: datetime
    company_id: int | None
    company: str
    person: str = ""
    frm: str = ""
    to: str = ""
    who: str = ""
    why: str = ""
    href: str = ""
    enquiry_id: int | None = None
    channel: str = ""
    category: str = ""
    unit: str = ""  # SMA-214: what it counts once (a person for prospect outreach); empty = the company

    @property
    def company_key(self) -> str:
        return f"c{self.company_id}" if self.company_id else f"e{self.enquiry_id}" if self.enquiry_id else f"p{self.person}"

    @property
    def key(self) -> str:
        return self.unit or self.company_key


@dataclass
class Tile:
    key: str
    label: str
    group: str
    source: str
    events: int  # SMA-214: distinct companies (enquiries) or people (prospect outreach), each once
    companies: int
    prev_events: int
    note: str = ""
    records: int = 0
    unit: str = "companies"

    @property
    def delta(self) -> int:
        return self.events - self.prev_events

    @property
    def direction(self) -> str:
        return "up" if self.delta > 0 else ("down" if self.delta < 0 else "flat")


@dataclass
class FunnelStage:
    key: str
    label: str
    count: int
    pct_prev: float | None
    median_days: float | None
    n_times: int
    note: str = ""


@dataclass
class BreakdownRow:
    label: str
    enquiries: int
    qualified: int | None
    reply_rate: float | None
    replied: int
    contacted: int
    meetings: int
    customers: int

    @property
    def low(self) -> bool:
        return self.enquiries < LOW_N


@dataclass
class Target:
    key: str
    label: str
    per_week: float | None
    target: float | None
    actual: int

    @property
    def pct(self) -> int | None:
        return round(100 * self.actual / self.target) if self.target else None


@dataclass
class Coverage:
    label: str
    records: int
    feeds: str
    status: str
    ok: bool


@dataclass
class Outcomes:
    period: str
    period_label: str
    start: datetime
    end: datetime
    tiles: list[Tile]
    funnel: list[FunnelStage]
    breakdowns: dict[str, list[BreakdownRow]]
    reasons: list[tuple[str, int]]
    reasons_from: list[tuple[str, int]]
    leads_now: list[tuple[str, int]]
    targets: list[Target]
    coverage: list[Coverage]
    enquiry_to_customer: tuple[int, int]
    facts: list[Fact] = field(default_factory=list)
    reasons_by_pipeline: dict[str, list[tuple[str, int]]] = field(default_factory=dict)

    @property
    def compare_label(self) -> str:
        return labels(self.period, self.start, self.end)[1]

    @property
    def range_label(self) -> str:
        return range_text(self.start, self.end)

    @property
    def start_date(self) -> date:
        return self.start.astimezone(get_settings().tz).date()

    @property
    def end_date(self) -> date:
        return (self.end - timedelta(seconds=1)).astimezone(get_settings().tz).date()

    def tiles_in(self, group: str) -> list[Tile]:
        return [t for t in self.tiles if t.group == group]

    def drill(self, metric: str) -> list[Fact]:
        rows = [f for f in self.facts if f.metric == metric]
        return sorted(rows, key=lambda f: f.at, reverse=True)

    @property
    def closed_total(self) -> int:
        return sum(n for _, n in self.reasons)


# ------------------------------------------------------------------------------------------------ SMA-224: where a closed company is now
CLOSED_METRICS = ("enquiries_closed", "outreach_closed", "outreach_contacts_closed", "lead_lost")


def stage_now(db: Session, company_ids: Iterable[int | None]) -> dict[int, str]:
    """{company id: its stage today, e.g. "Closed · Not interested", "Lead · Proposal sent", "Prospect · Contacted"}.
    A company closed in the period may have been reopened or moved on since."""
    from sales0.db.models import Company
    from sales0.services.crm import lifecycle

    ids = {i for i in company_ids if i}
    if not ids:
        return {}
    out: dict[int, str] = {}
    for cid, stage, sub, off in db.execute(select(Company.id, Company.stage, Company.sub_status, Company.off_ramp).where(Company.id.in_(ids))):
        if off:
            out[cid] = "Closed · " + lifecycle.OFF_RAMP_LABELS.get(off, off.replace("_", " ").capitalize())
        elif stage:
            out[cid] = lifecycle.stage_label(stage) + (f" · {lifecycle.sub_label(sub)}" if sub and sub != "active" else "")
        else:
            out[cid] = "Not in pipeline"
    return out


# ------------------------------------------------------------------------------------------------ the window
def _day_start(d: date) -> datetime:
    return datetime.combine(d, datetime.min.time(), tzinfo=get_settings().tz).astimezone(UTC)


def custom_range(start_date: date | None, end_date: date | None, now: datetime | None = None) -> tuple[date, date]:
    """SMA-144: a picked date range, checked: both dates, start on or before end, not in the future, at most 2 years."""
    from sales0.errors import DomainError

    today = ensure_utc(now or utcnow()).astimezone(get_settings().tz).date()
    if start_date is None or end_date is None:
        raise DomainError("range_invalid", "Pick both a start date and an end date.", 400)
    if start_date > end_date:
        raise DomainError("range_invalid", "The start date must be on or before the end date.", 400)
    if end_date > today:
        raise DomainError("range_invalid", "The end date cannot be in the future.", 400)
    if (end_date - start_date).days + 1 > MAX_CUSTOM_DAYS:
        raise DomainError("range_invalid", "Pick a range of at most two years.", 400)
    return start_date, end_date


def week_back(period: str) -> int | None:
    """"wk3" -> 3 (weeks before the latest complete week); None for any other period."""
    rest = period[len(WEEK_PREFIX):] if period.startswith(WEEK_PREFIX) else ""
    return int(rest) if rest.isdigit() and int(rest) < 520 else None


def week_dates(n: int, now: datetime | None = None) -> tuple[date, date]:
    """(Monday, Sunday) of the complete week ``n`` weeks before the latest complete one."""
    today = ensure_utc(now or utcnow()).astimezone(get_settings().tz).date()
    monday = today - timedelta(days=today.weekday()) - timedelta(days=7 * (n + 1))
    return monday, monday + timedelta(days=6)


def week_choices(now: datetime | None = None, n: int = WEEK_CHOICES) -> list[tuple[str, str]]:
    out = []
    for i in range(n):
        mon, sun = week_dates(i, now)
        span = f"{mon.day}-{sun.day} {sun:%b}" if mon.month == sun.month else f"{mon.day} {mon:%b}-{sun.day} {sun:%b}"
        out.append((f"{WEEK_PREFIX}{i}", f"Week: {span}"))
    return out


def window(period: str, now: datetime | None = None, *, start_date: date | None = None, end_date: date | None = None
           ) -> tuple[str, datetime, datetime]:
    n = week_back(period)
    if n is not None:
        mon, sun = week_dates(n, now)
        return f"{WEEK_PREFIX}{n}", _day_start(mon), _day_start(sun + timedelta(days=1))
    if period == CUSTOM:
        first, last = custom_range(start_date, end_date, now)
        return CUSTOM, _day_start(first), _day_start(last + timedelta(days=1))
    period = period if period in PERIODS else DEFAULT_PERIOD
    now = ensure_utc(now or utcnow())
    today = now.astimezone(get_settings().tz).date()
    days = PERIODS[period][1]
    first = today.replace(day=1) if days is None else today - timedelta(days=days - 1)
    return period, _day_start(first), _day_start(today + timedelta(days=1))


def _fmt(d: date) -> str:
    return f"{d.day} {d.strftime('%b %Y')}"


def labels(period: str, start: datetime, end: datetime) -> tuple[str, str]:
    """(what the period is, what it is compared with)."""
    tz = get_settings().tz
    first, last = start.astimezone(tz).date(), (end - timedelta(seconds=1)).astimezone(tz).date()
    days = (last - first).days + 1
    if week_back(period) is not None:
        before_first, before_last = first - timedelta(days=7), first - timedelta(days=1)
        return (f"the week of {_fmt(first)} to {_fmt(last)}", f"the week before ({_fmt(before_first)} to {_fmt(before_last)})")
    if period == CUSTOM:
        before_first, before_last = first - timedelta(days=days), first - timedelta(days=1)
        return (f"{_fmt(first)} to {_fmt(last)} ({days} day{'s' if days != 1 else ''})",
                f"the {days} day{'s' if days != 1 else ''} before ({_fmt(before_first)} to {_fmt(before_last)})")
    compare = {"1w": "the 7 days before", "4w": "the 4 weeks before", "8w": "the 8 weeks before", "13w": "the quarter before",
               "month": "the same number of days before"}[period]
    before_first, before_last = first - timedelta(days=days), first - timedelta(days=1)
    # SMA-209: the dates shown, always
    return (f"{_fmt(first)} to {_fmt(last)} ({PERIODS[period][0].lower()})",
            f"{compare} ({_fmt(before_first)} to {_fmt(before_last)})")


def range_text(start: datetime, end: datetime) -> str:
    """SMA-209: "1 Dec 2026 to 12 Dec 2026" for a window [start, end)."""
    tz = get_settings().tz
    return f"{_fmt(start.astimezone(tz).date())} to {_fmt((end - timedelta(seconds=1)).astimezone(tz).date())}"


def _local(at: datetime) -> date:
    return ensure_utc(at).astimezone(get_settings().tz).date()


def _offering_companies(db: Session, offering_id: int | None) -> set[int] | None:
    if not offering_id:
        return None
    ids = set(db.scalars(select(CompanyOffering.company_id).where(CompanyOffering.offering_id == offering_id)))
    ids |= {c for c in db.scalars(select(Enquiry.company_id).where(Enquiry.offering_id == offering_id, Enquiry.company_id.is_not(None)))}
    return ids


# ------------------------------------------------------------------------------------------------ facts
class _Ctx:
    def __init__(self, db: Session) -> None:
        self.db = db
        self.companies = dict(db.execute(select(Company.id, Company.name)).tuples().all())
        self.paths = dict(db.execute(select(Company.id, Company.pipeline_path)).tuples().all())
        self.enquiry_companies = set(db.scalars(select(Enquiry.company_id).where(Enquiry.company_id.is_not(None)).distinct()))
        self.prospect = {pid: (cid, src, origin, contact) for pid, cid, src, origin, contact in db.execute(
            select(Prospect.id, Prospect.company_id, Prospect.source, Prospect.origin_enquiry_id, Prospect.contact_id))}
        self.contact_names = {i: n or "" for i, n in db.execute(select(Contact.id, Contact.full_name))}
        self.firsts: dict[str, Any] | None = None  # the first contact / response per unit, over all time (computed once)

    def name(self, cid: int | None, fallback: str = "") -> str:
        return self.companies.get(cid, "") if cid else fallback

    def outreach(self, prospect_id: int | None, company_id: int | None) -> bool:
        """A company we approached (the Prospects board), not one that came in through an enquiry."""
        if prospect_id and prospect_id in self.prospect:
            _cid, src, origin, _c = self.prospect[prospect_id]
            if origin or src == "enquiry":
                return False
            if src in ("manual", "import", "sheet"):
                return self.paths.get(company_id or _cid) != "enquiry"
            company_id = company_id or _cid
        path = self.paths.get(company_id) if company_id else None
        if path:
            return path == "outreach"
        # SMA-269: not in the pipeline (or closed before it had a path): outreach unless an enquiry brought it in
        return company_id is not None and company_id not in self.enquiry_companies


def _href(company_id: int | None, enquiry_id: int | None = None) -> str:
    return f"/companies/{company_id}" if company_id else (f"/enquiries/{enquiry_id}" if enquiry_id else "")


def _enquiry_facts(db: Session, ctx: _Ctx, start: datetime, end: datetime) -> tuple[list[Fact], list[tuple[Any, ...]]]:
    rows = db.execute(
        select(Enquiry.id, Enquiry.date_added, Enquiry.company_id, Enquiry.company, Enquiry.author_name, Enquiry.contact_person,
               Enquiry.origin, Enquiry.requirement_summary, Enquiry.category, SeenPost.keyword_text)
        .outerjoin(SeenPost, SeenPost.id == Enquiry.seen_post_id)
        .where(relevant_clause(), Enquiry.date_added >= start, Enquiry.date_added < end)
    ).all()
    facts = [Fact("enquiries_added", ensure_utc(r.date_added), r.company_id, ctx.name(r.company_id, r.company or r.author_name or f"Enquiry {r.id}"),
                  r.contact_person or r.author_name or "", "", "Added", _origin_label(r.origin, r.keyword_text), r.requirement_summary or "",
                  _href(r.company_id, r.id), r.id) for r in rows]
    return facts, list(rows)


def _origin_label(origin: str, keyword_text: str | None) -> str:
    if origin == "manual":
        return "Added by hand"
    if keyword_text and keyword_text.startswith("watch:"):
        return "LinkedIn profile watch"
    return "LinkedIn keyword search" if origin == "discovery" else origin.title()


def _stage_facts(db: Session, ctx: _Ctx, start: datetime, end: datetime) -> list[Fact]:
    facts: list[Fact] = []
    rows = db.scalars(select(StageEvent).where(StageEvent.occurred_at >= start, StageEvent.occurred_at < end).order_by(StageEvent.occurred_at))
    enquiry_names = {}
    for ev in rows:
        cid = ev.company_id or (ctx.prospect.get(ev.prospect_id, (None,))[0] if ev.prospect_id else None)
        if ev.enquiry_id and ev.enquiry_id not in enquiry_names:
            e = db.get(Enquiry, ev.enquiry_id)
            enquiry_names[ev.enquiry_id] = (e.company or e.author_name or f"Enquiry {e.id}", e.contact_person or e.author_name or "") if e else ("", "")
        ename, eperson = enquiry_names.get(ev.enquiry_id, ("", "")) if ev.enquiry_id else ("", "")
        person = ""
        if ev.prospect_id and ev.prospect_id in ctx.prospect and ctx.prospect[ev.prospect_id][3]:
            person = ctx.contact_names.get(ctx.prospect[ev.prospect_id][3], "")
        base = {"at": ensure_utc(ev.occurred_at), "company_id": cid, "company": ctx.name(cid, ename), "person": person or eperson,
                "frm": (ev.from_stage or "").replace("_", " "), "to": ev.to_stage.replace("_", " "),
                "who": ev.actor if ev.trigger == "person" else f"{ev.trigger.title()} ({ev.actor})" if ev.actor not in ("system", "") else ev.trigger.title(),
                "why": ev.reason_text or "", "href": _href(cid, ev.enquiry_id), "enquiry_id": ev.enquiry_id, "channel": ev.channel or "",
                "category": ev.reason_category or ""}

        def add(metric: str, **over: Any) -> None:
            facts.append(Fact(metric, **{**base, **over}))  # noqa: B023

        outreach = ctx.outreach(ev.prospect_id, cid)
        if ev.entity == "enquiry":
            if ev.to_stage == "accepted":
                add("enquiries_qualified")
            elif ev.to_stage in CLOSED:
                add("enquiries_closed", category=ev.reason_category or categorize(ev.reason_text))
        elif ev.entity == "prospect":
            if ev.to_stage == "closed":  # first contacts and responses come from the touches (SMA-210/211)
                if (ev.reason_text or "") == "enquiry_discarded":
                    continue  # the enquiry's own discard already counts it
                add("outreach_closed" if outreach else "enquiries_closed", category=ev.reason_category or categorize(ev.reason_text))
                if outreach and person:
                    add("outreach_contacts_closed", category=ev.reason_category or "other")
        elif ev.entity == "lead":
            if ev.from_stage is None and ev.to_stage in LEAD_OPEN:
                add("converted_lead")
            if ev.to_stage == "engaged":
                add("lead_engaged")
            if ev.to_stage in ("lost", "no_response"):
                add("lead_lost", category=ev.reason_category or categorize(ev.reason_text or ev.to_stage))
        elif ev.entity == "customer":
            add("converted_customer")
        elif ev.entity == "company" and ev.to_stage == "closed":
            add("outreach_closed" if outreach else "enquiries_closed", category=ev.reason_category or categorize(ev.reason_text))
    return facts


def _activity_facts(db: Session, ctx: _Ctx, start: datetime, end: datetime) -> list[Fact]:
    facts: list[Fact] = []
    lo, hi = _local(start), _local(end - timedelta(seconds=1))
    for ev in db.scalars(select(ActivityEvent).where(ActivityEvent.happened_on >= lo, ActivityEvent.happened_on <= hi,
                                                     ActivityEvent.confidence >= MIN_CONFIDENCE)):
        cid = ev.company_id or (ctx.prospect.get(ev.prospect_id, (None,))[0] if ev.prospect_id else None)
        at = datetime.combine(ev.happened_on, datetime.min.time(), tzinfo=get_settings().tz).astimezone(UTC)
        person = ev.contact_name or (ctx.contact_names.get(ev.contact_id, "") if ev.contact_id else "")
        base = {"at": at, "company_id": cid, "company": ctx.name(cid, "—"), "person": person, "to": ACTIVITY_TYPE_LABELS[ev.event_type],
                "who": "Read from a " + ev.source.replace("_", " ") + (" (AI)" if ev.read_by == "ai" else ""),
                "why": f"{ev.channel.title()}, {ev.direction}", "href": _href(cid), "channel": ev.channel}
        out = ctx.outreach(ev.prospect_id, cid)
        if ev.event_type in ACTIVITY_METRIC:  # SMA-269: an outreach company's pricing question is outreach
            facts.append(Fact(("outreach_" if out else "") + ACTIVITY_METRIC[ev.event_type], **base))  # type: ignore[arg-type]
        if out and person:
            if ev.event_type in ("rejection", "no_response"):
                facts.append(Fact("outreach_contacts_closed", **{**base, "category": "rejected_by_them" if ev.event_type == "rejection"
                                                                   else "no_response"}))  # type: ignore[arg-type]
    return facts


def _deck_facts(db: Session, ctx: _Ctx, start: datetime, end: datetime) -> list[Fact]:
    """SMA-215: a new custom profile or proposal = a deck of that type, on its date of creation (sending it again, or an email
    with an attachment, adds nothing)."""
    lo, hi = _local(start), _local(end - timedelta(seconds=1))
    tz = get_settings().tz
    out = []
    for d in db.scalars(select(Deck).where(Deck.kind.in_(tuple(DECK_METRICS)), Deck.made_on.is_not(None), Deck.made_on >= lo, Deck.made_on <= hi)):
        at = datetime.combine(d.made_on, datetime.min.time(), tzinfo=tz).astimezone(UTC)  # type: ignore[arg-type]
        out.append(Fact(DECK_METRICS[d.kind], at, None, d.name, "", "", "New " + ("custom profile" if d.kind == "custom_profile" else "proposal"),
                        "Deck upload", d.filename, f"/outreach/decks#deck-{d.id}", unit=f"d{d.id}"))
    return out


def _meeting_facts(db: Session, ctx: _Ctx, start: datetime, end: datetime) -> list[Fact]:
    """SMA-100: a meeting held = one logged on the company page."""
    out = []
    for m in db.scalars(select(Meeting).where(Meeting.held_at >= start, Meeting.held_at < end)):
        people = ", ".join(n or "" for n in db.scalars(
            select(Contact.full_name).join(MeetingPerson, MeetingPerson.contact_id == Contact.id).where(MeetingPerson.meeting_id == m.id)))
        out.append(Fact("outreach_meetings" if ctx.outreach(None, m.company_id) else "meetings", ensure_utc(m.held_at), m.company_id, ctx.name(m.company_id, "—"), people, "", "Meeting held",
                        m.actor, m.title, _href(m.company_id)))
    return out


def _touch_facts(db: Session, ctx: _Ctx, start: datetime, end: datetime) -> list[Fact]:
    """SMA-210/211/214: first contact and first response, once per company (enquiries) or person (prospect outreach)."""
    from sales0.services.activity import touches

    if ctx.firsts is None:
        ctx.firsts = touches.by_path(db, ctx.outreach)
    out = []
    for metric, firsts in ctx.firsts.items():
        for key, t in firsts.items():
            if not start <= t.at < end:
                continue
            out.append(Fact(metric, t.at, t.company_id, ctx.name(t.company_id, "—"), t.person,
                            "", EXTRA_METRICS.get(metric, METRICS.get(metric, ("",)))[0], t.source, "",
                            _href(t.company_id), None, t.channel, "", key if metric == "outreach_started" else ""))
    return out


def _dedupe_people(facts: list[Fact]) -> list[Fact]:
    """A person counts once per metric (the first time) for the outreach-contact metrics."""
    seen: set[tuple[str, int | None, str]] = set()
    out = []
    for f in sorted(facts, key=lambda f: f.at):
        if f.metric in ("outreach_contacts_closed",):
            k = (f.metric, f.company_id, f.person.strip().lower())
            if k in seen:
                continue
            seen.add(k)
        out.append(f)
    return out


def facts_for(db: Session, start: datetime, end: datetime, *, offering_id: int | None = None, ctx: _Ctx | None = None,
              owner_id: int | None = None) -> tuple[list[Fact], list[tuple[Any, ...]]]:
    ctx = ctx or _Ctx(db)
    enq, rows = _enquiry_facts(db, ctx, start, end)
    facts = _dedupe_people(enq + _stage_facts(db, ctx, start, end) + _activity_facts(db, ctx, start, end)
                           + _meeting_facts(db, ctx, start, end) + _touch_facts(db, ctx, start, end) + _deck_facts(db, ctx, start, end))
    allowed = _offering_companies(db, offering_id)
    if allowed is not None:
        offering_enquiries = set(db.scalars(select(Enquiry.id).where(Enquiry.offering_id == offering_id)))
        facts = [f for f in facts if (f.company_id in allowed) or (f.company_id is None and f.enquiry_id in offering_enquiries)]
        rows = [r for r in rows if (r.company_id in allowed) or (r.company_id is None and r.id in offering_enquiries)]
    if owner_id is not None:  # SMA-274: the company's current owner; decks have no company, so they stay
        owned = set(db.scalars(select(Company.id).where(Company.owner_member_id == owner_id)))
        facts = [f for f in facts if f.company_id in owned or f.metric in DECK_METRICS.values()]
        rows = [r for r in rows if r.company_id in owned]
    return facts, rows


# ------------------------------------------------------------------------------------------------ the page
SHARED_GROUPS = ("Conversion", "Leads by stage")  # SMA-269: shown with the split (from enquiries / from outreach)


def _tiles(facts: list[Fact], prev: list[Fact], outreach: Any = None) -> list[Tile]:
    by: dict[str, list[Fact]] = defaultdict(list)
    for f in facts:
        by[f.metric].append(f)
    before: dict[str, set[str]] = defaultdict(set)
    for f in prev:
        before[f.metric].add(f.key)
    out = []
    for key, (label, group, source) in METRICS.items():
        rows = by.get(key, [])
        note = ""
        if group in SHARED_GROUPS and outreach is not None and rows:
            out_keys = {f.key for f in rows if outreach(None, f.company_id)}
            note = f"{len({f.key for f in rows}) - len(out_keys)} from enquiries · {len(out_keys)} from outreach"
        out.append(Tile(key, label, group, source, len({f.key for f in rows}), len({f.company_key for f in rows}), len(before.get(key, ())),
                        note=note, records=len(rows),
                        unit="people" if key in PEOPLE_METRICS else "decks" if key in DECK_METRICS.values() else "companies"))
    return out


def _median_days(pairs: Iterable[tuple[datetime | None, datetime | None]]) -> tuple[float | None, int]:
    vals = [(ensure_utc(b) - ensure_utc(a)).total_seconds() / 86400 for a, b in pairs if a and b and b >= a]
    return (round(statistics.median(vals), 1) if vals else None), len(vals)


def _funnel(db: Session, facts: list[Fact], enquiry_rows: list[tuple[Any, ...]]) -> list[FunnelStage]:
    def companies(metric: str) -> set[str]:
        return {f.company_key for f in facts if f.metric == metric}

    added = {f"c{r.company_id}" if r.company_id else f"e{r.id}" for r in enquiry_rows}
    qualified = companies("enquiries_qualified")
    contacted = companies("enquiries_contacted") | companies("outreach_companies")
    lead = companies("converted_lead")
    engaged = companies("lead_engaged")
    won = companies("converted_customer")
    # time in stage, from the whole stage history (all time: a stage entered before the period still counts)
    first: dict[tuple[int, str], datetime] = {}
    for cid, ent, to, frm, at in db.execute(select(StageEvent.company_id, StageEvent.entity, StageEvent.to_stage, StageEvent.from_stage,
                                                   StageEvent.occurred_at).where(StageEvent.company_id.is_not(None))):
        k = ("accepted" if (ent == "enquiry" and to == "accepted") else "contacted" if (ent == "prospect" and to == "contacted" and frm == "new")
             else "lead" if (ent == "lead" and frm is None and to in LEAD_OPEN) else "engaged" if (ent == "lead" and to == "engaged")
             else "won" if ent == "customer" else None)
        if k and ((cid, k) not in first or ensure_utc(at) < first[(cid, k)]):
            first[(cid, k)] = ensure_utc(at)
    added_at: dict[int, datetime] = {}
    for cid, at in db.execute(select(Enquiry.company_id, Enquiry.date_added).where(Enquiry.company_id.is_not(None), relevant_clause())):
        if cid not in added_at or ensure_utc(at) < added_at[cid]:
            added_at[cid] = ensure_utc(at)
    cids = {c for c, _ in first} | set(added_at)

    def span(a: str | None, b: str) -> tuple[float | None, int]:
        return _median_days(((added_at.get(c) if a is None else first.get((c, a))), first.get((c, b))) for c in cids)

    steps = [
        ("added", "Enquiries added", len(added), span(None, "accepted"), ""),
        ("qualified", "Qualified", len(qualified), span("accepted", "contacted"), ""),
        ("contacted", "Contacted", len(contacted), span("contacted", "lead"), "Enquiry companies and outreach companies"),
        ("lead", "Converted to lead", len(lead), span("lead", "engaged"), ""),
        ("engaged", "Engaged", len(engaged), span("engaged", "won"), ""),
        ("won", "Won", len(won), (None, 0), ""),
    ]
    out: list[FunnelStage] = []
    prev: int | None = None
    for key, label, n, (med, nt), note in steps:
        out.append(FunnelStage(key, label, n, round(100 * n / prev) if prev else None, med, nt, note))
        prev = n
    return out


def _breakdowns(db: Session, ctx: _Ctx, facts: list[Fact], enquiry_rows: list[tuple[Any, ...]]) -> dict[str, list[BreakdownRow]]:
    # per company (or enquiry when it has no company): did it qualify, get contacted, reply, meet, become a customer
    keys_of = {r.id: (f"c{r.company_id}" if r.company_id else f"e{r.id}") for r in enquiry_rows}
    qualified_e = {f.enquiry_id for f in facts if f.metric == "enquiries_qualified"}
    customers = {f"c{c}" for c in ctx.db.scalars(select(Client.company_id).where(Client.company_id.is_not(None)))}
    replied = {f"c{c}" for c in db.scalars(select(Prospect.company_id).where(Prospect.responded_at.is_not(None)))}
    replied |= {f"c{c}" for c in db.scalars(select(ActivityEvent.company_id).where(
        ActivityEvent.event_type.in_(("reply", "interest", "meeting_held")), ActivityEvent.confidence >= MIN_CONFIDENCE))}
    contacted = {f"c{c}" for c in db.scalars(select(Prospect.company_id).where(Prospect.contacted_at.is_not(None)))}
    met = {f"c{c}" for c in db.scalars(select(Meeting.company_id))}  # SMA-100: logged meetings only

    def row(label: str, ids: list[int]) -> BreakdownRow:
        keys = {keys_of[i] for i in ids}
        c = keys & contacted
        r = c & replied
        return BreakdownRow(label, len(ids), sum(1 for i in ids if i in qualified_e), round(100 * len(r) / len(c)) if c else None,
                            len(r), len(c), len(keys & met), len(keys & customers))

    def grouped(label_of: dict[int, str], order: list[str] | None = None) -> list[BreakdownRow]:
        groups: dict[str, list[int]] = defaultdict(list)
        for i, lbl in label_of.items():
            groups[lbl].append(i)
        labels = order or sorted(groups, key=lambda k: -len(groups[k]))
        return [row(lbl, groups[lbl]) for lbl in labels if groups.get(lbl)]

    ids = [r.id for r in enquiry_rows]
    source = {r.id: _origin_label(r.origin, r.keyword_text) for r in enquiry_rows}
    ctype = {r.id: ("Direct client" if r.category == "relevant_prospect" else ENQUIRY_CATEGORY_LABELS.get(r.category, r.category)) for r in enquiry_rows}
    group_of: dict[int, str] = {}
    if ids:
        for eid, gname in db.execute(select(EnquiryKeywordHit.enquiry_id, Keyword.group_name)
                                     .outerjoin(Keyword, Keyword.id == EnquiryKeywordHit.keyword_id)
                                     .where(EnquiryKeywordHit.enquiry_id.in_(ids))):
            if gname and eid not in group_of:
                group_of[eid] = gname
    kgroup = {i: group_of.get(i, "No keyword group") for i in ids}
    week = {r.id: "Week %02d" % _local(r.date_added).isocalendar()[1] for r in enquiry_rows}
    out = {
        "Source": grouped(source),
        "Company type": grouped(ctype),
        "Keyword group": grouped(kgroup),
        "Time period": grouped(week, sorted(set(week.values()))),
    }
    # outreach channel: first outreach and follow-ups per channel (stage history + what the notes say)
    sent: dict[str, set[str]] = defaultdict(set)
    events: Counter[str] = Counter()
    for f in facts:
        if f.metric in ("enquiries_contacted", "outreach_started") and f.channel:
            ch = "linkedin" if f.channel.startswith("linkedin") else f.channel
            sent[ch].add(f.company_key)
            events[ch] += 1
    ch_rows = []
    for ch, keys in sorted(sent.items(), key=lambda kv: -events[kv[0]]):
        r = keys & replied
        ch_rows.append(BreakdownRow(ch.title() if ch != "linkedin" else "LinkedIn", events[ch], None,
                                    round(100 * len(r) / len(keys)) if keys else None, len(r), len(keys), len(keys & met), len(keys & customers)))
    out["Outreach channel"] = ch_rows
    return out


def _targets(db: Session, facts: list[Fact], start: datetime, end: datetime) -> list[Target]:
    weeks = max(1, round((end - start).total_seconds() / 86400)) / 7  # weekly targets scaled to the days shown (SMA-144)
    per = stored_targets(db)
    actual = {
        "enquiries": sum(1 for f in facts if f.metric == "enquiries_added"),
        "prospects": len({f.company_key for f in facts if f.metric in ("enquiries_qualified", "outreach_started")}),
        "won": len({f.key for f in facts if f.metric == "converted_customer"}),
    }
    return [Target(k, TARGET_LABELS[k], per[k], max(1, round(per[k] * weeks)) if per[k] else None, actual[k]) for k in TARGET_KEYS]


def stored_targets(db: Session) -> dict[str, float | None]:
    out: dict[str, float | None] = {}
    for k in TARGET_KEYS:
        row = db.get(AppMeta, TARGET_PREFIX + k)
        try:
            out[k] = float(row.value) if row and row.value not in ("", "none") else (None if row else TARGET_DEFAULTS[k])
        except ValueError:
            out[k] = TARGET_DEFAULTS[k]
    return out


def set_target(db: Session, key: str, per_week: float | None) -> None:
    from sales0.errors import DomainError

    if key not in TARGET_KEYS:
        raise DomainError("target_invalid", "Targets exist for enquiries, prospects and won only.", 400)
    if per_week is not None and (per_week < 0 or per_week > 10000):
        raise DomainError("value_invalid", "Enter a weekly target between 0 and 10000.", 400)
    row = db.get(AppMeta, TARGET_PREFIX + key)
    value = "none" if per_week is None else f"{per_week:g}"
    if row is None:
        db.add(AppMeta(key=TARGET_PREFIX + key, value=value))
    else:
        row.value = value
    db.flush()


def _coverage(db: Session, start: datetime, end: datetime) -> list[Coverage]:
    from sales0.services.activity import notes

    read, total = notes.coverage(db)
    n_enq = db.scalar(select(func.count(Enquiry.id)).where(Enquiry.date_added >= start, Enquiry.date_added < end)) or 0
    n_co = db.scalar(select(func.count(Company.id)).where(Company.stage.is_not(None))) or 0
    n_ct = db.scalar(select(func.count(Contact.id))) or 0
    n_fu = db.scalar(select(func.count(FollowUpNote.id)).where(FollowUpNote.created_at >= start, FollowUpNote.created_at < end)) or 0
    n_tl = db.scalar(select(func.count(TimelineEvent.id)).where(TimelineEvent.occurred_at >= start, TimelineEvent.occurred_at < end)) or 0
    n_st = db.scalar(select(func.count(StageEvent.id)).where(StageEvent.occurred_at >= start, StageEvent.occurred_at < end)) or 0
    n_dk = db.scalar(select(func.count(Deck.id)).where(Deck.kind.in_(tuple(DECK_METRICS)))) or 0
    n_undated = db.scalar(select(func.count(Deck.id)).where(Deck.kind.in_(tuple(DECK_METRICS)), Deck.made_on.is_(None))) or 0
    no_channel = db.scalar(select(func.count(ActivityEvent.id)).where(ActivityEvent.channel == "other",
                                                                      ActivityEvent.happened_on >= _local(start))) or 0
    return [
        Coverage("Enquiries", n_enq, "Enquiries added, source, keyword group, qualified, closed", "Complete", True),
        Coverage("Companies and contacts", n_co + n_ct, f"{n_co} companies in the pipeline, {n_ct} people", "Complete", True),
        Coverage("Follow-ups and notes", total, "Pricing, outreach by channel, replies",
                 "All read" if read == total else f"{read} of {total} read so far", read == total),
        Coverage("Follow-up log", n_fu, "Outreach by channel, time to reply",
                 "Complete" if not no_channel else f"Channel not said on {no_channel} entries", not no_channel),
        Coverage("Activity timeline", n_tl, "Stage changes, emails sent, board moves", "Complete", True),
        Coverage("Decks", n_dk, "New custom profiles and proposals (by their date of creation)",
                 "Complete" if not n_undated else f"Date of creation missing on {n_undated} decks", not n_undated),
        Coverage("Stage history", n_st, "Conversions, time in stage, closed reasons, who moved what",
                 "Old lead stages mapped to the new ones", True),
    ]


def build(db: Session, *, period: str = DEFAULT_PERIOD, offering_id: int | None = None, now: datetime | None = None,
          start_date: date | None = None, end_date: date | None = None, owner_id: int | None = None) -> Outcomes:
    from sales0.services import activity

    activity.sync(db)  # the stage history follows the timeline before anything is counted
    period, start, end = window(period, now, start_date=start_date, end_date=end_date)
    span = end - start
    ctx = _Ctx(db)
    facts, rows = facts_for(db, start, end, offering_id=offering_id, ctx=ctx, owner_id=owner_id)
    prev, _prev_rows = facts_for(db, start - span, start, offering_id=offering_id, ctx=ctx, owner_id=owner_id)
    tiles = _tiles(facts, prev, ctx.outreach)
    closed = [f for f in facts if f.metric in ("enquiries_closed", "outreach_closed", "lead_lost")]
    by_cat: Counter[str] = Counter()
    seen: set[tuple[str, str]] = set()
    for f in closed:
        if (f.key, f.metric) in seen:
            continue
        seen.add((f.key, f.metric))
        by_cat[CLOSE_CATEGORY_LABELS.get(f.category or "other", "Other")] += 1
    # SMA-274: closed reasons for each pipeline (a lost lead belongs to the pipeline its company came through)
    by_pipe: dict[str, Counter[str]] = {"Enquiry sourcing": Counter(), "Prospect outreach": Counter()}
    seen_p: set[tuple[str, str]] = set()
    for f in closed:
        pipe = ("Prospect outreach" if f.metric == "outreach_closed" or (f.metric == "lead_lost" and ctx.outreach(None, f.company_id))
                else "Enquiry sourcing")
        if (f.key, pipe) in seen_p:
            continue
        seen_p.add((f.key, pipe))
        by_pipe[pipe][CLOSE_CATEGORY_LABELS.get(f.category or "other", "Other")] += 1
    from_stage: Counter[str] = Counter()
    for f in closed:
        from_stage["Enquiry" if f.metric == "enquiries_closed" else "Prospect outreach" if f.metric == "outreach_closed" else "Lead"] += 1
    leads_now = [(s.replace("_", " ").capitalize(), n) for s, n in db.execute(
        select(Lead.stage, func.count()).where(Lead.closed_at.is_(None), Lead.stage.in_(LEAD_OPEN)).group_by(Lead.stage))]
    added_rows = rows
    cust = {c for c in db.scalars(select(Client.company_id).where(Client.company_id.is_not(None)))}
    e2c = (len({r.company_id for r in added_rows if r.company_id in cust}), len(added_rows))
    out = Outcomes(
        period, labels(period, start, end)[0], start, end, tiles, _funnel(db, facts, rows), _breakdowns(db, ctx, facts, rows),
        by_cat.most_common(), from_stage.most_common(), sorted(leads_now), _targets(db, facts, start, end), _coverage(db, start, end),
        e2c, facts,
    )
    out.reasons_by_pipeline = {k: v.most_common() for k, v in by_pipe.items()}
    return out


__all__ = ["CUSTOM", "DEFAULT_PERIOD", "PAGE_DEFAULT", "week_choices", "week_dates", "week_back", "custom_range", "labels", "GROUPS", "LOW_N", "METRICS", "PERIODS", "TARGET_KEYS", "Fact", "Outcomes", "build", "facts_for",
           "set_target", "stored_targets", "window"]
