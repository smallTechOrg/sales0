"""SMA-97: the Inbox - what needs a person today, highest priority first.

* Reviews waiting for you (follow-ups someone asked you to review - SMA-96).
* Your follow-ups due today or overdue.
* Enquiries waiting for review (the Enquiries page, highest priority first).
* Insights, worked out from the data with no AI call: companies stuck with no activity for ``STUCK_DAYS``, companies in
  play with no next follow-up planned, work the AI could not do, and this week against last week.

Read-only; never raises for one broken section (a section that fails is left out and logged).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc, local_today
from sales0.config import get_settings
from sales0.db.models import Company, Enquiry, Flag, FollowUp, Prospect, TimelineEvent
from sales0.logging import get_logger
from sales0.services.crm import priority
from sales0.services.crm.views import FollowUpView

log = get_logger("sales0.home")

STUCK_DAYS = 14
LIST_MAX = 8
PRIORITY_RANK = {"high": 0, "medium": 1, "low": 2}


@dataclass(frozen=True)
class Insight:
    kind: str  # stuck | no_next | ai_missed | trend
    text: str
    href: str
    priority: str | None = None
    tone: str = "info"  # info | warn


@dataclass
class HomeView:
    member_name: str | None
    reviews: list[FollowUpView] = field(default_factory=list)
    overdue: list[FollowUpView] = field(default_factory=list)
    due_today: list[FollowUpView] = field(default_factory=list)
    enquiries_waiting: int = 0
    enquiries: list[Any] = field(default_factory=list)  # EnquiryCardView, highest priority first
    insights: list[Insight] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not (self.reviews or self.overdue or self.due_today or self.enquiries_waiting or self.insights)


def _safe(name: str, fn, default):  # type: ignore[no-untyped-def]
    try:
        return fn()
    except Exception:  # noqa: BLE001 - one section never breaks the Inbox
        log.warning("home_section_failed", section=name, exc_info=True)
        return default


def _active_companies(db: Session, offering_id: int | None) -> list[tuple[int, str, str | None]]:
    """(id, name, priority) of the companies in play: on a board, not closed."""
    stmt = select(Company.id, Company.name, priority.of_company(Company.id)).where(Company.stage.is_not(None), Company.off_ramp.is_(None))
    if offering_id:
        from sales0.services.crm import company_offerings

        stmt = stmt.where(Company.id.in_(company_offerings.companies_with(offering_id)))
    return [(int(i), n, p) for i, n, p in db.execute(stmt.limit(2000)).all()]


def _last_activity(db: Session, ids: list[int]) -> dict[int, datetime]:
    if not ids:
        return {}
    out: dict[int, datetime] = {}
    by_company = select(TimelineEvent.company_id, func.max(TimelineEvent.occurred_at)).where(
        TimelineEvent.company_id.in_(ids)).group_by(TimelineEvent.company_id)
    by_prospect = (select(Prospect.company_id, func.max(TimelineEvent.occurred_at))
                   .join(TimelineEvent, TimelineEvent.prospect_id == Prospect.id)
                   .where(Prospect.company_id.in_(ids)).group_by(Prospect.company_id))  # fmt: skip
    for stmt in (by_company, by_prospect):
        for cid, at in db.execute(stmt).all():
            if cid is not None and at is not None:
                at = ensure_utc(at)
                out[int(cid)] = max(out.get(int(cid), at), at)
    return out


def _by_priority(rows: list[tuple[Any, ...]], prio_index: int) -> list[tuple[Any, ...]]:
    return sorted(rows, key=lambda r: PRIORITY_RANK.get(r[prio_index] or "", 3))


def stuck_insights(db: Session, *, now: datetime, offering_id: int | None = None) -> list[Insight]:
    companies = _active_companies(db, offering_id)
    last = _last_activity(db, [c[0] for c in companies])
    cutoff = now - timedelta(days=STUCK_DAYS)
    rows = []
    for cid, name, prio in companies:
        at = last.get(cid)
        if at is None or at < cutoff:
            days = (now - at).days if at else None
            rows.append((cid, name, prio, days))
    out = []
    for cid, name, prio, days in _by_priority(rows, 2)[:LIST_MAX]:
        when = f"no activity for {days} days" if days is not None else "no activity recorded yet"
        out.append(Insight("stuck", f"{name} has been stuck: {when}.", f"/companies/{cid}", prio, "warn"))
    return out


def no_next_insights(db: Session, *, offering_id: int | None = None) -> list[Insight]:
    """Companies being worked (contacted, in follow-up, or a lead) with nothing scheduled next."""
    no_follow = select(Flag.entity_id).where(Flag.entity_type == "prospect", Flag.kind == "no_follow_up", Flag.cleared_at.is_(None))
    stmt = (select(Company.id, Company.name, priority.of_company(Company.id))
            .join(Prospect, Prospect.company_id == Company.id)
            .where(Company.off_ramp.is_(None), Prospect.status == "open", Prospect.next_follow_up_on.is_(None),
                   Prospect.id.not_in(no_follow),
                   or_(Company.stage == "lead", Prospect.stage.in_(("contacted", "follow_up", "final_follow_up"))))
            .distinct())  # fmt: skip
    if offering_id:
        from sales0.services.crm import company_offerings

        stmt = stmt.where(Company.id.in_(company_offerings.companies_with(offering_id)))
    rows = _by_priority([tuple(r) for r in db.execute(stmt.limit(500)).all()], 2)[:LIST_MAX]
    return [Insight("no_next", f"{name}: no next follow-up planned.", f"/companies/{cid}#follow-ups", prio, "warn")
            for cid, name, prio in rows]


def trend_insights(db: Session, *, now: datetime) -> list[Insight]:
    """This week against last week: enquiries accepted, follow-ups done (observed numbers, no interpretation)."""
    week, prev = now - timedelta(days=7), now - timedelta(days=14)

    def count(stmt) -> tuple[int, int]:  # type: ignore[no-untyped-def]
        return (int(db.scalar(stmt(week, now)) or 0), int(db.scalar(stmt(prev, week)) or 0))

    accepted = count(lambda a, b: select(func.count()).select_from(Enquiry).where(
        Enquiry.review_status == "accepted", Enquiry.decided_at >= a, Enquiry.decided_at < b))
    done = count(lambda a, b: select(func.count()).select_from(FollowUp).where(FollowUp.done_at >= a, FollowUp.done_at < b))
    out = []
    for label, (this, last), href in (("enquiries accepted", accepted, "/inbox?tab=accepted"),
                                       ("follow-ups done", done, "/metrics")):
        if this or last:
            arrow = "up from" if this > last else ("down from" if this < last else "same as")
            out.append(Insight("trend", f"{this} {label} in the last 7 days ({arrow} {last} the week before).", href))
    return out


def ai_insights(db: Session) -> list[Insight]:
    from sales0.services import ai_status

    return [Insight("ai_missed", m.text, m.href, None, "warn") for m in ai_status.missed(db)]


def build(db: Session, *, member: Any = None, now: datetime | None = None, offering_id: int | None = None) -> HomeView:
    from sales0.services import inbox as inbox_service
    from sales0.services.crm import followups

    now = now or datetime.now(UTC)
    today: date = local_today(get_settings().tz, now)
    member_id = getattr(member, "id", None)
    view = HomeView(member_name=getattr(member, "name", None))
    view.reviews = _safe("reviews", lambda: followups.reviews_waiting(db, member_id=member_id, today=today), [])
    due = _safe("due", lambda: followups.list_due(db, today=today, member_id=member_id), None)
    if due is not None:
        view.overdue, view.due_today = due.overdue, due.due_today
    page = _safe("enquiries", lambda: inbox_service.list_enquiries(db, "review", None, page_size=5, offering_id=offering_id), None)
    if page is not None:
        view.enquiries_waiting, view.enquiries = int(page.counts.get("review", 0)), list(page.items)
    view.insights = (
        _safe("ai", lambda: ai_insights(db), [])
        + _safe("stuck", lambda: stuck_insights(db, now=now, offering_id=offering_id), [])
        + _safe("no_next", lambda: no_next_insights(db, offering_id=offering_id), [])
        + _safe("trend", lambda: trend_insights(db, now=now), [])
    )
    return view


def attention_count(db: Session, *, member: Any = None) -> int:
    """The Inbox nav badge: reviews waiting for you + your follow-ups due."""
    from sales0.services.crm import followups

    member_id = getattr(member, "id", None)
    try:
        today = local_today(get_settings().tz)
        due = followups.list_due(db, today=today, member_id=member_id)
        return len(followups.reviews_waiting(db, member_id=member_id, today=today)) + len(due.overdue) + len(due.due_today)
    except Exception:  # noqa: BLE001 - a badge never breaks a page
        log.warning("home_badge_failed", exc_info=True)
        return 0


__all__ = ["STUCK_DAYS", "HomeView", "Insight", "attention_count", "build"]
