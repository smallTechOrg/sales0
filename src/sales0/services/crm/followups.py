"""Follow-up reminders: schedule on contact, the due list (shown on the Inbox), complete (with the channel) / reschedule / custom / cancel.

The three auto reminders (Follow-up 1, 2, Final) exist from the first contact on, each with an editable date. Before
the first contact they are only a PLAN (``plan``: contact day + SALES0_FOLLOWUP_DAYS_*, shown in the Log contact form,
editable there); they become rows when the contact is logged (or an email is sent). Assumed: planned dates are not
stored before contact - the agent adjusts them in the Log contact form or inline afterwards.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from sqlalchemy import and_, func, select
from sqlalchemy.orm import Session

from sales0.clock import local_today
from sales0.config import get_settings
from sales0.db.models import Contact, Flag, FollowUp, Lead, OutreachMessage, Prospect, TeamMember
from sales0.db.models.enums_crm import FOLLOW_UP_CHANNELS
from sales0.errors import DomainError
from sales0.services._common import clip, now_or, not_found
from sales0.services.crm import timeline
from sales0.services.crm.actor import SYSTEM, TEAM, Actor
from sales0.services.crm.stages import TERMINAL_LEAD_STAGES
from sales0.services.crm.views import DuePanel, FollowUpView

KIND_LABELS = {
    "follow_up_1": "Follow-up 1",
    "follow_up_2": "Follow-up 2",
    "final_follow_up": "Final follow-up",
    "custom": "Follow-up",
}
_OPEN = (FollowUp.done_at.is_(None), FollowUp.cancelled_at.is_(None))
AUTO_KINDS = ("follow_up_1", "follow_up_2", "final_follow_up")
CHANNEL_LABELS = {"whatsapp": "WhatsApp", "linkedin": "LinkedIn", "email": "Email", "call": "Call"}
assert tuple(CHANNEL_LABELS) == FOLLOW_UP_CHANNELS


DEFAULT_PLANNED_CHANNEL = "email"


def check_channel(channel: str | None, *, required: bool = False) -> str | None:
    """A valid channel key (lowercased) or None; ``followup_invalid`` otherwise."""
    value = (channel or "").strip().lower() or None
    if value is None and required:
        raise DomainError("followup_invalid", "Choose how it was done: WhatsApp, LinkedIn, Email or Call.", 400)
    if value is not None and value not in CHANNEL_LABELS:
        raise DomainError("followup_invalid", "Choose how it was done: WhatsApp, LinkedIn, Email or Call.", 400)
    return value


def _check_date(d: object) -> date:
    if not isinstance(d, date) or isinstance(d, datetime) or not (2000 <= d.year <= 2100):
        raise DomainError("followup_invalid", "Choose a valid date for the follow-up.", 400)
    return d


def plan(contact_day: date) -> list[tuple[str, str, date]]:
    """(kind, label, due date) of the three auto reminders for a contact on ``contact_day`` (settings offsets)."""
    s = get_settings()
    days = (s.followup_days_1, s.followup_days_2, s.followup_days_final)
    return [(k, KIND_LABELS[k], contact_day + timedelta(days=n)) for k, n in zip(AUTO_KINDS, days, strict=True)]


def _today(now: datetime | None = None) -> date:
    return local_today(get_settings().tz, now)


def _view(f: FollowUp, who: str, today: date) -> FollowUpView:
    return FollowUpView(
        id=f.id, prospect_id=f.prospect_id, lead_id=f.lead_id, who=who, kind=f.kind,
        kind_label=KIND_LABELS.get(f.kind, f.kind), due_on=f.due_on, note=f.note,
        overdue=(f.done_at is None and f.cancelled_at is None and f.due_on < today),
        auto=bool(f.auto), done=f.done_at is not None, done_at=f.done_at, channel=f.channel,
        channel_label=CHANNEL_LABELS.get(f.channel or "", None),
        planned_channel=f.planned_channel or "email", planned_channel_label=CHANNEL_LABELS.get(f.planned_channel or "email", "Email"),
    )


def _draft_map(db: Session, ids: list[int]) -> dict[int, tuple[int, str]]:
    """follow_up id -> (newest follow-up email message id, its state) for the reminders that have an email draft."""
    if not ids:
        return {}
    out: dict[int, tuple[int, str]] = {}
    for fid, mid, state in db.execute(
        select(OutreachMessage.follow_up_id, OutreachMessage.id, OutreachMessage.state)
        .where(OutreachMessage.follow_up_id.in_(ids)).order_by(OutreachMessage.id)
    ).all():
        out[fid] = (mid, state)
    return out


def views_for(db: Session, rows: list[FollowUp], today: date | None = None) -> list[FollowUpView]:
    today = today or _today()
    pids = {r.prospect_id for r in rows if r.prospect_id}
    lids = {r.lead_id for r in rows if r.lead_id}
    names: dict[int, str] = dict(db.execute(select(Prospect.id, Prospect.name).where(Prospect.id.in_(pids))).all()) if pids else {}
    lead_names: dict[int, str] = (
        dict(db.execute(select(Lead.id, Prospect.name).join(Prospect, Prospect.id == Lead.prospect_id).where(Lead.id.in_(lids))).all())
        if lids else {}
    )
    drafts = _draft_map(db, [r.id for r in rows])
    member_ids = {m for r in rows for m in (r.assignee_member_id, r.reviewer_member_id, r.created_by_member_id) if m}
    members = dict(db.execute(select(TeamMember.id, TeamMember.name).where(TeamMember.id.in_(member_ids))).all()) if member_ids else {}
    cids = {r.contact_id for r in rows if r.contact_id}
    people = dict(db.execute(select(Contact.id, func.coalesce(Contact.full_name, Contact.email)).where(Contact.id.in_(cids))).all()) if cids else {}
    pids_all = pids | set(db.scalars(select(Lead.prospect_id).where(Lead.id.in_(lids)))) if lids else pids
    company_of = dict(db.execute(select(Prospect.id, Prospect.company_id).where(Prospect.id.in_(pids_all))).all()) if pids_all else {}
    lead_prospect = dict(db.execute(select(Lead.id, Lead.prospect_id).where(Lead.id.in_(lids))).all()) if lids else {}
    out = []
    for r in rows:
        v = _view(r, names.get(r.prospect_id, "") if r.prospect_id else lead_names.get(r.lead_id, ""), today)
        extra = {
            "company_id": company_of.get(r.prospect_id or lead_prospect.get(r.lead_id)),
            "assignee_member_id": r.assignee_member_id, "assignee_name": members.get(r.assignee_member_id),
            "contact_id": r.contact_id, "contact_name": people.get(r.contact_id),
            "created_by_name": members.get(r.created_by_member_id),
            "review_status": r.review_status, "reviewer_member_id": r.reviewer_member_id,
            "reviewer_name": members.get(r.reviewer_member_id), "review_request": r.review_request, "review_note": r.review_note,
        }  # fmt: skip
        if r.id in drafts:
            extra.update({"draft_message_id": drafts[r.id][0], "draft_state": drafts[r.id][1]})
        out.append(v.model_copy(update=extra))
    return out


def refresh_next(db: Session, prospect_id: int) -> None:
    """``prospects.next_follow_up_on`` = earliest open reminder of the prospect."""
    nxt = db.scalar(select(func.min(FollowUp.due_on)).where(FollowUp.prospect_id == prospect_id, *_OPEN))
    p = db.get(Prospect, prospect_id)
    if p is not None and p.next_follow_up_on != nxt:
        p.next_follow_up_on = nxt
        db.flush()


def _owner_ids(db: Session, f: FollowUp) -> tuple[int | None, int | None]:
    """(prospect_id, lead_id) with the prospect of a lead reminder resolved."""
    if f.prospect_id:
        return f.prospect_id, None
    ld = db.get(Lead, f.lead_id) if f.lead_id else None
    return (ld.prospect_id if ld else None), f.lead_id


def _event(db: Session, f: FollowUp, kind: str, body: str, actor: Actor, now: datetime | None, data: dict | None = None) -> None:
    prospect_id, lead_id = _owner_ids(db, f)
    subject = ("lead", lead_id) if lead_id else ("prospect", prospect_id or 0)
    timeline.add_event(
        db, subject_type=subject[0], subject_id=subject[1] or 0, kind=kind, body=body,
        data={"follow_up_id": f.id, "kind": f.kind, "due_on": f.due_on.isoformat(), **(data or {})},
        actor=actor, occurred_at=now, prospect_id=prospect_id,
    )


def _get(db: Session, follow_up_id: int) -> FollowUp:
    f = db.get(FollowUp, follow_up_id)
    if f is None:
        raise not_found()
    return f


def schedule_for_contact(
    db: Session, prospect_id: int, contacted_at: datetime, *, now: datetime | None = None, due_dates: dict[str, date] | None = None,
    channels: dict[str, str] | None = None,
) -> list[FollowUpView]:
    """The three reminders (calendar days from the contact date, or the agent's ``due_dates`` per kind; ``channels`` =
    the planned channel per kind, default email). No-op with ``no_follow_up`` or open auto reminders."""
    s = get_settings()
    p = db.get(Prospect, prospect_id)
    if p is None:
        raise not_found()
    if not s.followup_auto_schedule:
        return []  # q23: nothing pre-scheduled; reminders come from the follow-up log
    if db.scalar(select(Flag.id).where(Flag.entity_type == "prospect", Flag.entity_id == p.id, Flag.kind == "no_follow_up", Flag.cleared_at.is_(None))):
        return []
    if db.scalar(select(FollowUp.id).where(FollowUp.prospect_id == p.id, FollowUp.auto.is_(True), *_OPEN).limit(1)):
        return []
    stamp = now_or(now)
    base = local_today(s.tz, contacted_at)
    created: list[FollowUp] = []
    for kind, _label, default in plan(base):
        due = _check_date((due_dates or {}).get(kind) or default)
        f = FollowUp(prospect_id=p.id, kind=kind, due_on=due, auto=True, created_at=stamp, updated_at=stamp,
                     planned_channel=check_channel((channels or {}).get(kind)) or DEFAULT_PLANNED_CHANNEL)
        db.add(f)
        created.append(f)
    db.flush()
    refresh_next(db, p.id)
    timeline.add_event(
        db, subject_type="prospect", subject_id=p.id, kind="follow_up_added",
        body="Follow-ups scheduled: " + ", ".join(f"{KIND_LABELS[f.kind]} on {f.due_on.isoformat()}" for f in created),
        data={"follow_up_ids": [f.id for f in created], "due": [f.due_on.isoformat() for f in created],
              "channels": [f.planned_channel for f in created]},
        actor=SYSTEM, occurred_at=stamp, prospect_id=p.id,
    )
    return views_for(db, created, _today(now))


def _due_query(today: date):  # type: ignore[no-untyped-def]
    no_follow = select(Flag.entity_id).where(Flag.entity_type == "prospect", Flag.kind == "no_follow_up", Flag.cleared_at.is_(None))
    return (
        select(FollowUp)
        .outerjoin(Lead, Lead.id == FollowUp.lead_id)
        .join(Prospect, Prospect.id == func.coalesce(FollowUp.prospect_id, Lead.prospect_id))
        .where(
            *_OPEN,
            FollowUp.due_on <= today,
            Prospect.id.not_in(no_follow),
            ~and_(FollowUp.prospect_id.is_not(None), Prospect.status != "open"),
        )
    )


def list_due(db: Session, *, today: date | None = None, member_id: int | None = None) -> DuePanel:
    """Open reminders due today / overdue (prospects with ``no_follow_up`` excluded).

    ``member_id`` keeps only prospects whose latest actor is that team member."""
    today = today or _today()
    from sales0.services.crm import priority

    # SMA-57: highest priority first, then the oldest due date
    stmt = _due_query(today).order_by(priority.rank_order(priority.of_prospect()), FollowUp.due_on, FollowUp.id)
    if member_id is not None:  # SMA-96: theirs = assigned to them, or assigned to nobody yet (anyone can take it)
        stmt = stmt.where((FollowUp.assignee_member_id == member_id) | FollowUp.assignee_member_id.is_(None))
    views = views_for(db, list(db.scalars(stmt)), today)
    return DuePanel(due_today=[v for v in views if v.due_on == today], overdue=[v for v in views if v.due_on < today],
                    reviews=reviews_waiting(db, member_id=member_id, today=today))


def reviews_waiting(db: Session, *, member_id: int | None = None, today: date | None = None) -> list[FollowUpView]:
    """SMA-96: open follow-ups whose review was asked for (of ``member_id``, else everyone's), oldest request first."""
    from sales0.services.crm import priority

    stmt = (select(FollowUp).outerjoin(Lead, Lead.id == FollowUp.lead_id)
            .join(Prospect, Prospect.id == func.coalesce(FollowUp.prospect_id, Lead.prospect_id))
            .where(*_OPEN, FollowUp.review_status == "requested"))  # fmt: skip
    if member_id is not None:
        stmt = stmt.where(FollowUp.reviewer_member_id == member_id)
    rows = list(db.scalars(stmt.order_by(priority.rank_order(priority.of_prospect()), FollowUp.updated_at, FollowUp.id)))
    return views_for(db, rows, today)


def due_count(db: Session, *, today: date | None = None) -> int:
    """Due follow-ups (the Pipeline nav badge)."""
    today = today or _today()
    return int(db.scalar(select(func.count()).select_from(_due_query(today).subquery())) or 0)


def complete(
    db: Session, follow_up_id: int, *, actor: Actor = TEAM, note: str | None = None, channel: str | None = None,
    now: datetime | None = None, done_on: date | None = None,
) -> FollowUpView:
    """Mark done, recording HOW (``channel``) and a note. SMA-96: an approved review already holds the notes, so only
    the sent date is needed - the planned channel and the review's note are used when none are given."""
    f = _get(db, follow_up_id)
    if f.review_status == "requested" and f.done_at is None and f.cancelled_at is None:
        raise DomainError("followup_in_review", "This follow-up is waiting for its review - it can be done once approved.", 409)
    if f.review_status == "approved":
        channel = channel or f.planned_channel
        note = note or f.review_note
    channel = check_channel(channel)
    note = (note or "").strip() or None
    stamp = now_or(now)
    if done_on is not None:
        if done_on > _today(now):
            raise DomainError("followup_invalid", "The sent date cannot be in the future.", 400)
        from datetime import time as _time

        from sales0.clock import ensure_utc

        stamp = ensure_utc(datetime.combine(done_on, _time(12, 0), tzinfo=get_settings().tz)) if done_on != _today(now) else stamp
    if f.done_at is None and f.cancelled_at is None:
        f.done_at, f.done_actor, f.updated_at, f.channel = stamp, actor.label[:80], stamp, channel
        if note:
            f.note = clip(note, 300)
        db.flush()
        how = f" via {CHANNEL_LABELS[channel]}" if channel else ""
        _event(db, f, "follow_up_done", f"{KIND_LABELS.get(f.kind, f.kind)} done{how}" + (f": {note}" if note else ""), actor, now,
               data={**({"channel": channel} if channel else {}), **({"note": note} if note else {})})
        from sales0.services.activity import member_log  # SMA-265: the permanent record of who did it

        member_log.record_follow_up_done(db, f, actor, now=stamp)
        stop_drafts(db, [f.id], f"{KIND_LABELS.get(f.kind, f.kind)} was done{how}", now=stamp)  # a pending draft is moot now
        if f.prospect_id and f.kind != "custom":  # earlier auto reminders are done too (the company does NOT move)
            complete_up_to(db, f.prospect_id, f.kind, actor=actor, now=now, reason=f"{KIND_LABELS.get(f.kind, f.kind)} was done")
        if f.prospect_id:  # a done reminder never moves the company (a person moves it)
            refresh_next(db, f.prospect_id)
    return views_for(db, [f], _today(now))[0]


_KIND_ORDER = {"follow_up_1": 1, "follow_up_2": 2, "final_follow_up": 3}
# SMA-17: a prospect stage -> the last planned reminder it covers ("Follow-up" = the first one; leads cover all)
_STAGE_COVERS = {"new": 0, "contacted": 0, "follow_up": 1, "final_follow_up": 3}


def _reminder_rank(kind_or_stage: str) -> int:
    from sales0.db.models.enums_crm import canonical_stage

    if kind_or_stage in _KIND_ORDER:
        return _KIND_ORDER[kind_or_stage]
    return _STAGE_COVERS.get(canonical_stage(kind_or_stage) or "", 99)


def complete_up_to(db: Session, prospect_id: int, stage: str, *, actor: Actor, now: datetime | None = None,
                   reason: str | None = None) -> int:
    """Mark the open auto reminders whose stage is not after ``stage`` done (stage moved forward by hand, or a later
    reminder was done: ``reason``)."""
    from sales0.services.crm.stages import stage_label

    stamp = now_or(now)
    n = 0
    done: list[FollowUp] = []
    upto = _reminder_rank(stage)
    for f in db.scalars(select(FollowUp).where(FollowUp.prospect_id == prospect_id, FollowUp.kind != "custom", *_OPEN)):
        if _reminder_rank(f.kind) <= upto:
            f.done_at, f.done_actor, f.updated_at = stamp, actor.label[:80], stamp
            n += 1
            done.append(f)
    if n:
        db.flush()
        why = reason or f"stage moved to {stage_label(stage)}"
        stop_drafts(db, [f.id for f in done], why, now=stamp)
        for f in done:
            _event(db, f, "follow_up_done", f"{KIND_LABELS.get(f.kind, f.kind)} done ({why})", actor, stamp,
                   data={"auto": True, "stage": stage})
        refresh_next(db, prospect_id)
    return n


def snooze(db: Session, follow_up_id: int, due_on: date, *, actor: Actor = TEAM, now: datetime | None = None) -> FollowUpView:
    """Change an open reminder's date (Snooze and the inline date edit). Same date = no-op."""
    f = _get(db, follow_up_id)
    if not isinstance(due_on, date) or isinstance(due_on, datetime) or f.done_at is not None or f.cancelled_at is not None:
        raise DomainError("followup_invalid", "Choose a valid date for the follow-up.", 400)
    _check_date(due_on)
    old = f.due_on
    if old == due_on:
        return views_for(db, [f], _today(now))[0]
    f.due_on, f.updated_at = due_on, now_or(now)
    db.flush()
    _event(db, f, "follow_up_added", f"{KIND_LABELS.get(f.kind, f.kind)} moved from {old.isoformat()} to {due_on.isoformat()}", actor, now,
           data={"snoozed_from": old.isoformat()})
    if f.prospect_id:
        refresh_next(db, f.prospect_id)
    return views_for(db, [f], _today(now))[0]


def set_planned_channel(
    db: Session, follow_up_id: int, channel: str, *, actor: Actor = TEAM, now: datetime | None = None,
) -> FollowUpView:
    """Change HOW an open reminder is planned to be done (WhatsApp / LinkedIn / Email / Call). Only Email ones are
    AI-drafted; switching away from Email rejects a pending draft for it. Same channel = no-op."""
    f = _get(db, follow_up_id)
    new = check_channel(channel, required=True)
    if f.done_at is not None or f.cancelled_at is not None:
        raise DomainError("followup_invalid", "This follow-up is already finished.", 400)
    old = f.planned_channel or DEFAULT_PLANNED_CHANNEL
    if old == new:
        return views_for(db, [f], _today(now))[0]
    f.planned_channel, f.updated_at = new, now_or(now)
    db.flush()
    _event(db, f, "follow_up_added", f"{KIND_LABELS.get(f.kind, f.kind)} will be done via {CHANNEL_LABELS[new]} (was {CHANNEL_LABELS.get(old, old)})",
           actor, now, data={"planned_channel": new, "was": old})
    if new != "email":
        stop_drafts(db, [f.id], f"planned channel changed to {CHANNEL_LABELS[new]}", now=now)
    return views_for(db, [f], _today(now))[0]


def stop_drafts(db: Session, follow_up_ids: list[int], why: str, *, now: datetime | None = None) -> int:
    """Reject the NOT-yet-sent email drafts of these reminders (a reply arrived, it was done by hand, ...). Never touches
    a message that is sending/sent. Returns how many drafts were rejected."""
    if not follow_up_ids:
        return 0
    from sales0.services.outreach._shared import add_event

    n = 0
    for m in db.scalars(select(OutreachMessage).where(OutreachMessage.follow_up_id.in_(follow_up_ids),
                                                     OutreachMessage.state.in_(("draft", "edited", "approved", "failed")))):
        if m.state == "failed" and m.send_outcome_unknown:
            continue  # the outcome is unknown: a human decides in the outbox
        m.state, m.approved_at, m.approved_by_member_id, m.content_sha256 = "rejected", None, None, None
        m.error = f"Follow-up stopped: {why}."[:1000]
        m.updated_at = now_or(now)
        add_event(db, m.id, "follow_up_stopped", None, why, now)
        n += 1
    if n:
        db.flush()
    return n


def add_custom(
    db: Session, *, prospect_id: int | None = None, lead_id: int | None = None, due_on: date, note: str | None = None,
    actor: Actor = TEAM, now: datetime | None = None, planned_channel: str | None = None,
    assignee_member_id: int | None = None, contact_id: int | None = None, reviewer_member_id: int | None = None,
    review_request: str | None = None,
) -> FollowUpView:
    """A follow-up on a date (SMA-96: the only kind of "do this later" - there are no separate reminders). It is
    assigned to ``assignee_member_id`` (default: whoever adds it), optionally with a contact, and optionally sent for
    review first (``reviewer_member_id`` + what to review)."""
    if (prospect_id is None) == (lead_id is None):
        raise ValueError("add_custom needs exactly one of prospect_id / lead_id")
    if not isinstance(due_on, date) or isinstance(due_on, datetime) or not (2000 <= due_on.year <= 2100):
        raise DomainError("followup_invalid", "Choose a valid date for the follow-up.", 400)
    if prospect_id is not None and db.get(Prospect, prospect_id) is None:
        raise not_found()
    if lead_id is not None and db.get(Lead, lead_id) is None:
        raise not_found()
    stamp = now_or(now)
    _check_member(db, assignee_member_id)
    _check_member(db, reviewer_member_id)
    if contact_id is not None and db.get(Contact, contact_id) is None:
        raise not_found()
    f = FollowUp(prospect_id=prospect_id, lead_id=lead_id, kind="custom", due_on=due_on, note=clip(note, 300), auto=False,
                 created_at=stamp, updated_at=stamp, planned_channel=check_channel(planned_channel) or DEFAULT_PLANNED_CHANNEL,
                 assignee_member_id=assignee_member_id or actor.member_id, contact_id=contact_id,
                 created_by_member_id=actor.member_id)  # fmt: skip
    db.add(f)
    db.flush()
    if f.assignee_member_id and f.assignee_member_id != actor.member_id:  # SMA-265: added for someone else
        from sales0.services.activity import member_log

        member_log.record_assignment(db, subject="follow_up", company_id=member_log.company_of_follow_up(db, f),
                                     from_member_id=None, to_member_id=f.assignee_member_id, actor=actor, follow_up_id=f.id, now=now)
    who = db.get(TeamMember, f.assignee_member_id) if f.assignee_member_id else None
    _event(db, f, "follow_up_added", f"Follow-up added for {due_on.isoformat()}" + (f", assigned to {who.name}" if who else "")
           + (f": {note.strip()}" if note and note.strip() else ""), actor, now,
           data={"assignee_member_id": f.assignee_member_id})  # fmt: skip
    if reviewer_member_id:
        request_review(db, f.id, reviewer_member_id, review_request or "", actor=actor, now=now)
    if prospect_id is not None:
        refresh_next(db, prospect_id)
    return views_for(db, [f], _today(now))[0]


def _check_member(db: Session, member_id: int | None) -> None:
    if member_id is not None:
        m = db.get(TeamMember, member_id)
        if m is None or not m.active:
            raise DomainError("followup_invalid", "Choose an active team member.", 400)


def _open(db: Session, follow_up_id: int) -> FollowUp:
    f = _get(db, follow_up_id)
    if f.done_at is not None or f.cancelled_at is not None:
        raise DomainError("followup_closed", "That follow-up is already done.", 409)
    return f


def assign(db: Session, follow_up_id: int, member_id: int, *, actor: Actor = TEAM, now: datetime | None = None) -> FollowUpView:
    """SMA-96: give the follow-up to someone else (it shows in their Inbox and due list)."""
    f = _open(db, follow_up_id)
    _check_member(db, member_id)
    if f.assignee_member_id != member_id:
        before = f.assignee_member_id
        f.assignee_member_id, f.updated_at = member_id, now_or(now)
        db.flush()
        from sales0.services.activity import member_log  # SMA-265

        member_log.record_assignment(db, subject="follow_up", company_id=member_log.company_of_follow_up(db, f),
                                     from_member_id=before, to_member_id=member_id, actor=actor, follow_up_id=f.id, now=now)
        _event(db, f, "note", f"Follow-up assigned to {db.get(TeamMember, member_id).name}", actor, now,
               data={"system": True, "assignee_member_id": member_id})  # fmt: skip
    return views_for(db, [f], _today(now))[0]


def request_review(db: Session, follow_up_id: int, reviewer_member_id: int, request: str, *, actor: Actor = TEAM,
                   now: datetime | None = None) -> FollowUpView:  # fmt: skip
    """SMA-96: before it is done, someone reviews it - approves a message, gathers information ("send me the live URL"),
    or gives the go-ahead. ``request`` says what to review."""
    f = _open(db, follow_up_id)
    _check_member(db, reviewer_member_id)
    text = (request or "").replace("\r\n", "\n").strip()  # SMA-230: keep line breaks
    if not text:
        raise DomainError("followup_invalid", "Say what to review (the message, the information needed, or what to approve).", 400)
    f.review_status, f.reviewer_member_id, f.review_request = "requested", reviewer_member_id, text[:1000]
    f.review_note, f.reviewed_at, f.updated_at = None, None, now_or(now)
    db.flush()
    _event(db, f, "note", f"Review asked of {db.get(TeamMember, reviewer_member_id).name}: {text[:200]}", actor, now,
           data={"system": True, "review": "requested", "reviewer_member_id": reviewer_member_id})  # fmt: skip
    return views_for(db, [f], _today(now))[0]


def review(db: Session, follow_up_id: int, decision: str, note: str, *, actor: Actor = TEAM,
           now: datetime | None = None) -> FollowUpView:  # fmt: skip
    """SMA-96: the reviewer answers - ``approve`` (with the approved message / information, so the person doing it only
    logs the sent date) or ``changes`` (what to change; they can ask for a review again)."""
    f = _open(db, follow_up_id)
    if f.review_status != "requested":
        raise DomainError("followup_invalid", "No review was asked for on this follow-up.", 409)
    if decision not in ("approve", "changes"):
        raise DomainError("followup_invalid", "Approve it, or send it back with what to change.", 400)
    text = (note or "").replace("\r\n", "\n").strip()  # SMA-230: keep line breaks
    if decision == "changes" and not text:
        raise DomainError("followup_invalid", "Say what should change.", 400)
    stamp = now_or(now)
    f.review_status = "approved" if decision == "approve" else "changes"
    f.review_note, f.reviewed_at, f.updated_at = (text[:1000] or None), stamp, stamp
    db.flush()
    verb = "approved" if decision == "approve" else "sent back"
    _event(db, f, "note", f"Review {verb}" + (f": {text[:200]}" if text else ""), actor, now,
           data={"system": True, "review": f.review_status})
    return views_for(db, [f], _today(now))[0]


def cancel_open(
    db: Session, *, prospect_id: int | None = None, lead_id: int | None = None, reason: str,
    actor: Actor = SYSTEM, now: datetime | None = None,
) -> int:
    """Cancel every open reminder of a prospect or lead (kept, with the reason). Returns how many."""
    if (prospect_id is None) == (lead_id is None):
        raise ValueError("cancel_open needs exactly one of prospect_id / lead_id")
    col = FollowUp.prospect_id == prospect_id if prospect_id is not None else FollowUp.lead_id == lead_id
    rows = list(db.scalars(select(FollowUp).where(col, *_OPEN)))
    if not rows:
        return 0
    stamp = now_or(now)
    for f in rows:
        f.cancelled_at, f.cancel_reason, f.updated_at = stamp, reason[:80], stamp
    db.flush()
    stop_drafts(db, [f.id for f in rows], reason.replace("_", " "), now=stamp)
    body = f"{len(rows)} follow-up(s) cancelled ({reason.replace('_', ' ')})"
    data = {"count": len(rows), "reason": reason, "follow_up_ids": [f.id for f in rows]}
    if prospect_id is not None:
        refresh_next(db, prospect_id)
        timeline.add_event(db, subject_type="prospect", subject_id=prospect_id, kind="follow_up_cancelled", body=body,
                           data=data, actor=actor, occurred_at=stamp, prospect_id=prospect_id)
    else:
        timeline.add_event(db, subject_type="lead", subject_id=lead_id or 0, kind="follow_up_cancelled", body=body,
                           data=data, actor=actor, occurred_at=stamp)
    return len(rows)


LEAD_CLOSE_REASONS: tuple[str, ...] = tuple(f"lead_{s}" for s in TERMINAL_LEAD_STAGES)  # what a terminal lead move writes


def _no_follow_up(db: Session, prospect_id: int | None) -> bool:
    if prospect_id is None:
        return False
    return db.scalar(select(Flag.id).where(Flag.entity_type == "prospect", Flag.entity_id == prospect_id, Flag.kind == "no_follow_up",
                                           Flag.cleared_at.is_(None)).limit(1)) is not None


def restore_cancelled(
    db: Session, *, prospect_id: int | None = None, lead_id: int | None = None, reasons: tuple[str, ...],
    since: datetime | None, move_to_prospect_id: int | None = None, move_to_lead_id: int | None = None, actor: Actor = SYSTEM,
    now: datetime | None = None,
) -> int:
    """SMA-166: undo the cancellation a close made, on a reopen. Restores the follow-ups of ONE owner (prospect or
    lead) that are not done, were cancelled with one of ``reasons`` at or after ``since`` (the close stamp, read by the
    caller before the reopen clears it). ``move_to_prospect_id`` / ``move_to_lead_id`` (at most one) re-attaches them to
    that prospect / lead (the old lead stays closed in history). Nothing is restored when the owning or the target
    prospect is marked ``no_follow_up``. Returns how many."""
    if (prospect_id is None) == (lead_id is None):
        raise ValueError("restore_cancelled needs exactly one of prospect_id / lead_id")
    if move_to_prospect_id is not None and move_to_lead_id is not None:
        raise ValueError("restore_cancelled takes at most one of move_to_prospect_id / move_to_lead_id")
    if since is None or not reasons:
        return 0
    owner_prospect = prospect_id
    if lead_id is not None:
        ld = db.get(Lead, lead_id)
        owner_prospect = ld.prospect_id if ld else None
    target_lead_prospect = None
    if move_to_lead_id is not None:
        target_lead = db.get(Lead, move_to_lead_id)
        if target_lead is None:
            raise ValueError("restore_cancelled: move_to_lead_id is not a lead")
        target_lead_prospect = target_lead.prospect_id
    if _no_follow_up(db, owner_prospect) or _no_follow_up(db, move_to_prospect_id) or _no_follow_up(db, target_lead_prospect):
        return 0
    col = FollowUp.prospect_id == prospect_id if prospect_id is not None else FollowUp.lead_id == lead_id
    rows = list(db.scalars(select(FollowUp).where(
        col, FollowUp.done_at.is_(None), FollowUp.cancelled_at.is_not(None), FollowUp.cancel_reason.in_(reasons),
        FollowUp.cancelled_at >= since,
    ).order_by(FollowUp.due_on, FollowUp.id)))
    if not rows:
        return 0
    stamp = now_or(now)
    by_reason: dict[str, int] = {}
    for f in rows:
        by_reason[f.cancel_reason or ""] = by_reason.get(f.cancel_reason or "", 0) + 1
        f.cancelled_at, f.cancel_reason, f.updated_at = None, None, stamp
        if move_to_prospect_id is not None:
            f.prospect_id, f.lead_id = move_to_prospect_id, None
        elif move_to_lead_id is not None:
            f.prospect_id, f.lead_id = None, move_to_lead_id
    db.flush()
    reason = max(by_reason, key=lambda r: by_reason[r])
    data = {"restored": True, "count": len(rows), "reason": reason, "follow_up_ids": [f.id for f in rows]}
    body = f"{len(rows)} follow-up(s) restored (reopened)"
    if owner_prospect is not None:
        refresh_next(db, owner_prospect)  # the source owner (it may have lost reminders to a re-attach)
    if move_to_lead_id is not None:
        if target_lead_prospect is not None and target_lead_prospect != owner_prospect:
            refresh_next(db, target_lead_prospect)
        timeline.add_event(db, subject_type="lead", subject_id=move_to_lead_id, kind="follow_up_added", body=body, data=data,
                           actor=actor, occurred_at=stamp, prospect_id=target_lead_prospect)
        return len(rows)
    target = move_to_prospect_id if move_to_prospect_id is not None else prospect_id
    if target is not None:
        if target != owner_prospect:
            refresh_next(db, target)
        timeline.add_event(db, subject_type="prospect", subject_id=target, kind="follow_up_added", body=body, data=data,
                           actor=actor, occurred_at=stamp, prospect_id=target)
    else:
        timeline.add_event(db, subject_type="lead", subject_id=lead_id or 0, kind="follow_up_added", body=body, data=data,
                           actor=actor, occurred_at=stamp, prospect_id=owner_prospect)
    return len(rows)


def for_prospect(db: Session, prospect_id: int, *, today: date | None = None, done_limit: int = 20) -> list[FollowUpView]:
    """Open reminders first (by date), then the most recent done ones."""
    today = today or _today()
    open_rows = list(db.scalars(select(FollowUp).where(FollowUp.prospect_id == prospect_id, *_OPEN).order_by(FollowUp.due_on, FollowUp.id)))
    done_rows = list(db.scalars(select(FollowUp).where(FollowUp.prospect_id == prospect_id, FollowUp.done_at.is_not(None))
                                .order_by(FollowUp.done_at.desc()).limit(done_limit)))
    return views_for(db, open_rows + done_rows, today)


def for_lead(db: Session, lead_id: int, *, today: date | None = None) -> list[FollowUpView]:
    today = today or _today()
    rows = list(db.scalars(select(FollowUp).where(FollowUp.lead_id == lead_id, FollowUp.cancelled_at.is_(None)).order_by(FollowUp.due_on, FollowUp.id)))
    return views_for(db, rows, today)


__all__ = [
    "AUTO_KINDS", "CHANNEL_LABELS", "LEAD_CLOSE_REASONS", "add_custom", "assign", "request_review", "review", "reviews_waiting", "cancel_open", "check_channel", "complete", "complete_up_to", "due_count",
    "for_lead", "for_prospect", "list_due", "plan", "refresh_next", "restore_cancelled", "schedule_for_contact", "set_planned_channel", "snooze",
    "stop_drafts", "views_for",
]
