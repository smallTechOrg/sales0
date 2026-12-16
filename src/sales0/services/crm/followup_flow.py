"""SMA-203: the follow-up section of the company page - one place for **+ New follow-up**, **Next up** and **History**.

* :func:`save_new` - the New follow-up form: "What happened" (a log entry: note, with whom, date, one or more mediums)
  and/or "Next follow-up" (what, when, for whom, optional review first). Either part, or both.
* :func:`mark_done` - Done on a row: a note (required), with whom, mediums; the log is saved against that follow-up and
  moves to History; optionally the next follow-up.
* :func:`send_for_review` / :func:`add_review` - Review is one click on a name; the same follow-up moves to the
  reviewer (it cannot be done meanwhile), who writes notes and sends it back. The notes show on it and in History.
* :func:`edit` / :func:`remove` - the ⋯ menu: Assign to, Move to (date), Remove.
* :func:`next_up` / :func:`history` - what the section lists.

Logs are ``follow_up_notes`` (the existing follow-up log) and follow-ups are ``follow_ups``, so everything existing is
carried over and analytics keep counting them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.clock import local_today
from sales0.config import get_settings
from sales0.db.models import FollowUp, FollowUpNote, Lead, Prospect, TeamMember
from sales0.errors import DomainError
from sales0.services._common import now_or
from sales0.services.crm import followup_log, followups, timeline
from sales0.services.crm.actor import TEAM, Actor

MEDIUMS: tuple[str, ...] = ("linkedin", "email", "whatsapp", "call", "other")
MEDIUM_LABELS = {"linkedin": "LinkedIn", "email": "Email", "whatsapp": "WhatsApp", "call": "Call", "other": "Other",
                 "meeting": "Meeting", "review": "Review"}
NOBODY = "nobody"  # "Nobody in particular"
WORKING_DAYS_AHEAD = 2
HISTORY_SHOWN = 4


def _invalid(message: str) -> DomainError:
    return DomainError("followup_invalid", message, 400)


def working_days_ahead(day: date, n: int = WORKING_DAYS_AHEAD) -> date:
    """``n`` working days after ``day`` (Saturday and Sunday skipped)."""
    out = day
    while n > 0:
        out += timedelta(days=1)
        if out.weekday() < 5:
            n -= 1
    return out


def _today() -> date:
    return local_today(get_settings().tz)


def _mediums(values: list[str]) -> list[str]:
    out = []
    for v in values:
        k = (v or "").strip().lower()
        if k in MEDIUMS and k not in out:
            out.append(k)
    return out


def _member(db: Session, member_id: int | None, what: str) -> int:
    if member_id is None:
        raise _invalid(f"Pick {what}.")
    m = db.get(TeamMember, member_id)
    if m is None or not m.active:
        raise _invalid(f"Pick {what} from the team.")
    return member_id


def _person(db: Session, prospect_id: int, contact: str | None) -> int | None:
    """``contact`` from the form: a contact id, or ``nobody``. Returns the id (None = nobody in particular)."""
    value = (contact or "").strip()
    if not value:
        raise _invalid("Pick the person you are logging this for (or Nobody in particular).")
    if value == NOBODY:
        return None
    try:
        cid = int(value)
    except ValueError:
        raise _invalid("Pick a person from the list.") from None
    if cid not in {i for i, _n in followup_log.people_for(db, prospect_id)}:
        raise _invalid("That person is not linked to this company.")
    return cid


@dataclass
class Target:
    """Where the follow-ups live: a prospect, or an open lead (whose log entries sit on its prospect)."""

    prospect_id: int
    lead_id: int | None = None


def target_of(db: Session, *, prospect_id: int | None = None, lead_id: int | None = None) -> Target:
    if lead_id is not None:
        ld = db.get(Lead, lead_id)
        if ld is None:
            raise DomainError("not_found", "That lead no longer exists.", 404)
        return Target(ld.prospect_id, ld.id)
    if prospect_id is None or db.get(Prospect, prospect_id) is None:
        raise DomainError("not_found", "That prospect no longer exists.", 404)
    return Target(prospect_id)


def _log(db: Session, t: Target, *, note: str, contact_id: int | None, happened_on: date, mediums: list[str], other: str | None,
         actor: Actor, done_follow_up_id: int | None = None, now: datetime | None = None) -> FollowUpNote:
    row = followup_log.add_note(db, None, t.prospect_id, note, how=mediums[0] if mediums[0] in followup_log.HOWS else "other",
                                happened_on=happened_on, contact_id=contact_id, next_followup=False, actor=actor, now=now)
    row.mediums = ",".join(mediums)
    row.other_medium = (" ".join((other or "").split())[:100] or None) if "other" in mediums else None
    row.done_follow_up_id = done_follow_up_id
    db.flush()
    return row


def _plan(db: Session, t: Target, *, text: str, due_on: date | None, for_member: int | None, reviewer: int | None,
          contact_id: int | None, medium: str | None, actor: Actor, now: datetime | None = None) -> FollowUp:
    what = " ".join((text or "").split())
    if not what:
        raise _invalid("Say what to do next.")
    if due_on is None:
        raise _invalid("Pick when the next follow-up is due.")
    if due_on < _today():
        raise _invalid("The next follow-up cannot be in the past.")
    owner = _member(db, for_member, "who the next follow-up is for")
    if reviewer is not None:
        _member(db, reviewer, "the reviewer")
        if reviewer == owner:
            raise _invalid("The reviewer must be someone else than the person it is for.")
    view = followups.add_custom(
        db, prospect_id=None if t.lead_id else t.prospect_id, lead_id=t.lead_id, due_on=due_on, note=what[:300], actor=actor,
        now=now, planned_channel=medium if medium in followups.CHANNEL_LABELS else None, assignee_member_id=owner,
        contact_id=contact_id,
    )  # fmt: skip
    f = db.get(FollowUp, view.id)
    assert f is not None
    if reviewer is not None:
        _to_review(db, f, reviewer, actor=actor, now=now)
    return f


def save_new(
    db: Session, t: Target, *, actor: Actor = TEAM, note: str = "", contact: str | None = None, happened_on: date | None = None,
    mediums: list[str] | None = None, other: str | None = None, plan_next: bool = False, next_text: str = "",
    next_on: date | None = None, for_member: int | None = None, reviewer: int | None = None, now: datetime | None = None,
) -> tuple[FollowUpNote | None, FollowUp | None]:
    """The New follow-up form. Either part, or both; each part must be complete."""
    has_log = bool((note or "").strip())
    if not has_log and not plan_next:
        raise _invalid("Fill in what happened, the next follow-up, or both.")
    contact_id: int | None = None
    if has_log or (contact or "").strip():
        contact_id = _person(db, t.prospect_id, contact) if (contact or "").strip() or has_log else None
    log = None
    picked = _mediums(mediums or [])
    if has_log:
        if happened_on is None:
            raise _invalid("Pick the date it happened.")
        if happened_on > _today():
            raise _invalid("The date it happened cannot be in the future.")
        if not picked:
            raise _invalid("Pick a medium for the log.")
        log = _log(db, t, note=note, contact_id=contact_id, happened_on=happened_on, mediums=picked, other=other, actor=actor, now=now)
    nxt = None
    if plan_next:
        nxt = _plan(db, t, text=next_text, due_on=next_on, for_member=for_member, reviewer=reviewer, contact_id=contact_id,
                    medium=picked[0] if picked else None, actor=actor, now=now)
        if log is not None:
            log.follow_up_id = nxt.id
            db.flush()
    return log, nxt


def _open(db: Session, follow_up_id: int) -> FollowUp:
    f = db.get(FollowUp, follow_up_id)
    if f is None or f.done_at is not None or f.cancelled_at is not None:
        raise DomainError("not_found", "That follow-up is already done or removed - refresh the page.", 404)
    return f


def _target_of_fu(db: Session, f: FollowUp) -> Target:
    if f.lead_id is not None:
        return target_of(db, lead_id=f.lead_id)
    return Target(f.prospect_id)  # type: ignore[arg-type]


def mark_done(
    db: Session, follow_up_id: int, *, actor: Actor = TEAM, note: str = "", contact: str | None = None,
    mediums: list[str] | None = None, other: str | None = None, plan_next: bool = False, next_text: str = "",
    next_on: date | None = None, for_member: int | None = None, now: datetime | None = None,
) -> tuple[FollowUpNote, FollowUp | None]:
    """Done: a note is required; the log is saved against this follow-up and the follow-up is finished."""
    f = _open(db, follow_up_id)
    if f.review_status == "requested":
        raise DomainError("followup_in_review", "This follow-up is with its reviewer - it can be done once the review is back.", 409)
    if not (note or "").strip():
        raise _invalid("Write what happened - a follow-up is marked done with a note.")
    picked = _mediums(mediums or [])
    if not picked:
        raise _invalid("Pick a medium.")
    t = _target_of_fu(db, f)
    contact_id = _person(db, t.prospect_id, contact)
    log = _log(db, t, note=note, contact_id=contact_id, happened_on=_today(), mediums=picked, other=other, actor=actor,
               done_follow_up_id=f.id, now=now)
    channel = picked[0] if picked[0] in followups.CHANNEL_LABELS else None
    followups.complete(db, f.id, actor=actor, note=None, channel=channel, now=now)  # the task keeps its text; the log holds the note
    nxt = None
    if plan_next:
        nxt = _plan(db, t, text=next_text, due_on=next_on, for_member=for_member, reviewer=None, contact_id=contact_id,
                    medium=picked[0], actor=actor, now=now)
        log.follow_up_id = nxt.id
        db.flush()
    return log, nxt


def _to_review(db: Session, f: FollowUp, reviewer: int, *, actor: Actor, now: datetime | None) -> None:
    f.review_status, f.reviewer_member_id, f.review_request = "requested", reviewer, None
    f.review_note, f.reviewed_at, f.updated_at = None, None, now_or(now)
    db.flush()
    name = db.get(TeamMember, reviewer).name  # type: ignore[union-attr]
    timeline.add_event(db, subject_type="lead" if f.lead_id else "prospect", subject_id=f.lead_id or f.prospect_id,  # type: ignore[arg-type]
                       kind="note", actor=actor, occurred_at=now_or(now), body=f"Follow-up sent to {name} for review: {f.note or ''}"[:500],
                       data={"system": True, "review": "requested", "follow_up_id": f.id, "reviewer_member_id": reviewer})


def send_for_review(db: Session, follow_up_id: int, reviewer: int | None, *, actor: Actor = TEAM, now: datetime | None = None) -> FollowUp:
    """Review: one click on a name. The same follow-up moves to the reviewer; no copy is made."""
    f = _open(db, follow_up_id)
    if f.review_status == "requested":
        raise DomainError("followup_invalid", "It is already with a reviewer.", 409)
    who = _member(db, reviewer, "the reviewer")
    if who == f.assignee_member_id:
        raise _invalid("Pick someone else than the person it is for.")
    _to_review(db, f, who, actor=actor, now=now)
    return f


def add_review(db: Session, follow_up_id: int, notes: str, *, actor: Actor = TEAM, now: datetime | None = None) -> FollowUp:
    """The reviewer's notes (required). The follow-up returns to its owner with the notes shown on it (and in History).
    The due date does not change. Only the reviewer can add the review."""
    f = _open(db, follow_up_id)
    if f.review_status != "requested":
        raise DomainError("followup_invalid", "This follow-up is not waiting for a review.", 409)
    if actor.member_id is None or actor.member_id != f.reviewer_member_id:
        raise DomainError("forbidden", "Only the reviewer can add the review.", 403)
    text = (notes or "").replace("\r\n", "\n").strip()  # SMA-230: keep line breaks
    if not text:
        raise _invalid("Write your review notes.")
    stamp = now_or(now)
    f.review_status, f.review_note, f.reviewed_at, f.updated_at = "approved", text[:1000], stamp, stamp
    db.flush()
    t = _target_of_fu(db, f)
    p = db.get(Prospect, t.prospect_id)
    db.add(FollowUpNote(
        prospect_id=t.prospect_id, company_id=p.company_id if p else None, raw_text=text[:2000], how="review", mediums="review",
        notes=text[:1000], happened_on=_today(), contact_id=f.contact_id, contact_name=None, structured_by="person",
        actor=actor.label[:80], actor_member_id=actor.member_id, created_at=stamp, done_follow_up_id=None,
    ))  # fmt: skip
    db.flush()
    timeline.add_event(db, subject_type="lead" if f.lead_id else "prospect", subject_id=f.lead_id or f.prospect_id,  # type: ignore[arg-type]
                       kind="note", actor=actor, occurred_at=stamp, body=f"Review sent back: {text[:300]}",
                       data={"system": True, "review": "returned", "follow_up_id": f.id})
    return f


def edit(db: Session, follow_up_id: int, *, assignee: int | None, due_on: date | None, actor: Actor = TEAM,
         now: datetime | None = None) -> FollowUp:
    """⋯ menu: Assign to and Move to (date), saved together."""
    f = _open(db, follow_up_id)
    if assignee is not None and assignee != f.assignee_member_id:
        followups.assign(db, f.id, _member(db, assignee, "who it is for"), actor=actor, now=now)
    if due_on is not None and due_on != f.due_on:
        followups.snooze(db, f.id, due_on, actor=actor, now=now)
    db.refresh(f)
    return f


def remove(db: Session, follow_up_id: int, *, actor: Actor = TEAM, now: datetime | None = None) -> None:
    f = _open(db, follow_up_id)
    stamp = now_or(now)
    f.cancelled_at, f.cancel_reason, f.updated_at = stamp, "removed", stamp
    db.flush()
    timeline.add_event(db, subject_type="lead" if f.lead_id else "prospect", subject_id=f.lead_id or f.prospect_id,  # type: ignore[arg-type]
                       kind="follow_up_cancelled", actor=actor, occurred_at=stamp, body=f"Follow-up removed: {f.note or ''}"[:500],
                       data={"follow_up_id": f.id, "reason": "removed"})
    if f.prospect_id:
        followups.refresh_next(db, f.prospect_id)


# ------------------------------------------------------------------------------------------------ what the section lists
@dataclass
class Row:
    id: int
    text: str
    due_on: date
    group: str  # overdue | today | later
    contact_name: str | None
    owner_id: int | None
    owner_name: str | None
    in_review: bool
    reviewer_id: int | None
    reviewer_name: str | None
    review_note: str | None
    reviewed_by: str | None
    planned_channel: str | None
    contact_id: int | None

    def mine(self, member_id: int | None) -> bool:
        return member_id is not None and (self.reviewer_id == member_id if self.in_review else self.owner_id == member_id)


@dataclass
class Entry:
    id: int
    happened_on: date
    person: str
    contact_id: int | None
    mediums: list[str]
    medium_labels: list[str]
    note: str
    by: str
    finished: str | None
    is_review: bool = False


@dataclass
class Section:
    rows: list[Row] = field(default_factory=list)
    entries: list[Entry] = field(default_factory=list)

    def group(self, name: str) -> list[Row]:
        return [r for r in self.rows if r.group == name]


def next_up(db: Session, t: Target) -> list[Row]:
    today = _today()
    views = followups.for_lead(db, t.lead_id, today=today) if t.lead_id else followups.for_prospect(db, t.prospect_id, today=today)
    rows = []
    for v in views:
        if v.done:
            continue
        group = "overdue" if v.due_on < today else ("today" if v.due_on == today else "later")
        rows.append(Row(v.id, v.note or v.kind_label, v.due_on, group, v.contact_name, v.assignee_member_id, v.assignee_name,
                        v.review_status == "requested", v.reviewer_member_id, v.reviewer_name,
                        v.review_note if v.review_status == "approved" else None,
                        v.reviewer_name if v.review_status == "approved" else None, v.planned_channel, v.contact_id))
    return sorted(rows, key=lambda r: (r.due_on, r.id))


def history(db: Session, t: Target, *, limit: int = 200) -> list[Entry]:
    rows = list(db.scalars(select(FollowUpNote).where(FollowUpNote.prospect_id == t.prospect_id)
                           .order_by(FollowUpNote.happened_on.desc(), FollowUpNote.id.desc()).limit(limit)))
    done_ids = [r.done_follow_up_id for r in rows if r.done_follow_up_id]
    finished = {i: (n or k) for i, n, k in db.execute(select(FollowUp.id, FollowUp.note, FollowUp.kind).where(FollowUp.id.in_(done_ids)))} if done_ids else {}
    out = []
    for r in rows:
        meds = [m for m in (r.mediums or r.how or "other").split(",") if m]
        labels = [MEDIUM_LABELS.get(m, m.title()) + (f" ({r.other_medium})" if m == "other" and r.other_medium else "") for m in meds]
        out.append(Entry(r.id, r.happened_on, r.contact_name or ("Nobody in particular" if r.how != "review" else ""), r.contact_id,
                         meds, labels, r.notes or r.raw_text, r.actor, finished.get(r.done_follow_up_id) if r.done_follow_up_id else None,
                         r.how == "review"))
    # follow-ups done without a log entry (by a stage move, or before SMA-203) are carried over into History too
    logged = set(done_ids)
    where = FollowUp.lead_id == t.lead_id if t.lead_id else FollowUp.prospect_id == t.prospect_id
    tz = get_settings().tz
    for f in db.scalars(select(FollowUp).where(where, FollowUp.done_at.is_not(None)).order_by(FollowUp.done_at.desc()).limit(limit)):
        if f.id in logged:
            continue
        m = f.channel or ""
        task = f.note or followups.KIND_LABELS.get(f.kind, f.kind)
        out.append(Entry(-f.id, f.done_at.astimezone(tz).date(), "", f.contact_id, [m] if m else [],
                         [MEDIUM_LABELS.get(m, m.title())] if m else [], f"Done: {task}", f.done_actor or "", task))
    out.sort(key=lambda e: (e.happened_on, e.id), reverse=True)
    return out


def last_mediums(entries: list[Entry]) -> tuple[str | None, list[str], dict[str, list[str]]]:
    """For prefilling the form: (the last entry's person, its mediums, each person's last mediums)."""
    real = [e for e in entries if not e.is_review]
    last_person = str(real[0].contact_id) if real and real[0].contact_id else (NOBODY if real else None)
    per: dict[str, list[str]] = {}
    for e in real:
        key = str(e.contact_id) if e.contact_id else NOBODY
        per.setdefault(key, [m for m in e.mediums if m in MEDIUMS])
    return last_person, ([m for m in real[0].mediums if m in MEDIUMS] if real else []), per


def section(db: Session, t: Target) -> Section:
    return Section(next_up(db, t), history(db, t))


__all__ = ["HISTORY_SHOWN", "MEDIUMS", "MEDIUM_LABELS", "NOBODY", "Section", "Target", "add_review", "edit", "history",
           "last_mediums", "mark_done", "next_up", "remove", "save_new", "section", "send_for_review", "target_of",
           "working_days_ahead"]


# ------------------------------------------------------------------------------------------------ SMA-207 summary line
@dataclass
class Summary:
    medium: str  # how we last reached them ("LinkedIn, Email"), or ""
    last_contacted: date | None
    next_on: date | None
    next_task: str
    overdue: bool


def summary(db: Session, t: Target | None, *, contacted_at: datetime | None = None) -> Summary:
    """Medium of contact, last contacted and the next follow-up, for the one-line summary in the company header."""
    tz = get_settings().tz
    last = None if t is None else db.scalars(
        select(FollowUpNote).where(FollowUpNote.prospect_id == t.prospect_id, FollowUpNote.how != "review")
        .order_by(FollowUpNote.happened_on.desc(), FollowUpNote.id.desc()).limit(1)).first()
    medium, last_on = "", None
    if last is not None:
        meds = [m for m in (last.mediums or last.how or "").split(",") if m]
        medium = ", ".join(MEDIUM_LABELS.get(m, m.title()) for m in meds)
        last_on = last.happened_on
    if t is not None and not medium:  # no log yet: the channel of the last follow-up done, if any
        where = FollowUp.lead_id == t.lead_id if t.lead_id else FollowUp.prospect_id == t.prospect_id
        ch = db.scalars(select(FollowUp.channel).where(where, FollowUp.done_at.is_not(None), FollowUp.channel.is_not(None))
                        .order_by(FollowUp.done_at.desc()).limit(1)).first()
        medium = MEDIUM_LABELS.get(ch or "", (ch or "").title())
    if contacted_at is not None:
        c = contacted_at.astimezone(tz).date() if contacted_at.tzinfo else contacted_at.date()
        last_on = max(last_on, c) if last_on else c
    rows = next_up(db, t) if t is not None else []
    nxt = rows[0] if rows else None
    return Summary(medium, last_on, nxt.due_on if nxt else None, nxt.text if nxt else "", bool(nxt and nxt.group == "overdue"))
