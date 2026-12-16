"""SMA-100: meetings held with a company. A person logs one (when, what, how, who was there, notes, the pasted
transcript); the company's history lists them newest first. Logging never moves the company on any board, and a
meeting only proposed or mentioned in a message is not a meeting held: Metrics counts these rows only."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from sales0.db.models import Contact, Meeting, MeetingPerson
from sales0.db.models.meetings import MEETING_KIND_LABELS, MEETING_KINDS
from sales0.errors import DomainError
from sales0.services._common import clip, not_found, now_or
from sales0.services.crm import timeline
from sales0.services.crm.actor import TEAM, Actor
from sales0.services.crm.lifecycle import company_row

MAX_NOTES = 20_000
MAX_TRANSCRIPT = 400_000  # a long call's transcript, pasted


@dataclass
class MeetingView:
    id: int
    company_id: int
    held_at: datetime
    title: str
    kind: str
    kind_label: str
    notes: str | None
    transcript: str | None
    actor: str
    people: list[tuple[int, str]] = field(default_factory=list)

    @property
    def people_ids(self) -> set[int]:
        return {i for i, _ in self.people}


def _invalid(message: str) -> DomainError:
    return DomainError("meeting_invalid", message, 400)


def _clean(title: str | None, kind: str | None, notes: str | None, transcript: str | None) -> tuple[str, str, str | None, str | None]:
    t = " ".join((title or "").split())[:200]
    if not t:
        raise _invalid("Give the meeting a title (e.g. Discovery call with the L&D team).")
    k = (kind or "video").strip().lower()
    if k not in MEETING_KINDS:
        raise _invalid("Choose how the meeting happened.")
    n = (notes or "").replace("\r\n", "\n").strip()  # SMA-230: LF only, breaks kept
    tr = (transcript or "").replace("\r\n", "\n").strip()
    if len(n) > MAX_NOTES:
        raise _invalid(f"The notes are too long (max {MAX_NOTES:,} characters).")
    if len(tr) > MAX_TRANSCRIPT:
        raise _invalid(f"The transcript is too long (max {MAX_TRANSCRIPT:,} characters) - paste the main part.")
    return t, k, n or None, tr or None


def _set_people(db: Session, meeting: Meeting, contact_ids: list[int]) -> None:
    ids = sorted({int(i) for i in contact_ids})
    if ids:
        found = set(db.scalars(select(Contact.id).where(Contact.id.in_(ids))))
        if found != set(ids):
            raise _invalid("One of the people no longer exists - refresh the page.")
    db.execute(delete(MeetingPerson).where(MeetingPerson.meeting_id == meeting.id))
    for cid in ids:
        db.add(MeetingPerson(meeting_id=meeting.id, contact_id=cid))
    db.flush()


def _get(db: Session, meeting_id: int, company_id: int | None = None) -> Meeting:
    m = db.get(Meeting, meeting_id)
    if m is None or (company_id is not None and m.company_id != company_id):
        raise not_found()
    return m


def add(
    db: Session, company_id: int, *, held_at: datetime, title: str, kind: str = "video", notes: str | None = None,
    transcript: str | None = None, contact_ids: list[int] | None = None, actor: Actor = TEAM, now: datetime | None = None,
) -> Meeting:
    company_row(db, company_id)
    stamp = now_or(now)
    if held_at > stamp:
        raise _invalid("A meeting is logged once it has happened - the date cannot be in the future.")
    t, k, n, tr = _clean(title, kind, notes, transcript)
    m = Meeting(company_id=company_id, held_at=held_at, title=t, kind=k, notes=n, transcript=tr, actor=clip(actor.label, 80) or "team",
                actor_member_id=actor.member_id, created_at=stamp, updated_at=stamp)
    db.add(m)
    db.flush()
    _set_people(db, m, contact_ids or [])
    # system=True: the notes reader skips it (the meeting is counted from this table, not read from text)
    timeline.add_event(db, subject_type="company", subject_id=company_id, company_id=company_id, kind="meeting", actor=actor,
                       occurred_at=held_at, body=f"Meeting held: {t}", data={"system": True, "meeting_id": m.id, "kind": k})
    return m


def update(
    db: Session, company_id: int, meeting_id: int, *, held_at: datetime, title: str, kind: str = "video", notes: str | None = None,
    transcript: str | None = None, contact_ids: list[int] | None = None, actor: Actor = TEAM, now: datetime | None = None,
) -> Meeting:
    m = _get(db, meeting_id, company_id)
    stamp = now_or(now)
    if held_at > stamp:
        raise _invalid("A meeting is logged once it has happened - the date cannot be in the future.")
    m.title, m.kind, m.notes, m.transcript = _clean(title, kind, notes, transcript)
    m.held_at, m.updated_at = held_at, stamp
    db.flush()
    _set_people(db, m, contact_ids or [])
    timeline.add_event(db, subject_type="company", subject_id=company_id, company_id=company_id, kind="note", actor=actor,
                       occurred_at=stamp, body=f"Meeting edited: {m.title}", data={"system": True, "meeting_id": m.id})
    return m


def remove(db: Session, company_id: int, meeting_id: int, *, actor: Actor = TEAM, now: datetime | None = None) -> None:
    m = _get(db, meeting_id, company_id)
    title = m.title
    db.delete(m)
    db.flush()
    timeline.add_event(db, subject_type="company", subject_id=company_id, company_id=company_id, kind="note", actor=actor,
                       occurred_at=now_or(now), body=f"Meeting removed: {title}", data={"system": True, "meeting_id": meeting_id})


def list_for(db: Session, company_id: int) -> list[MeetingView]:
    rows = list(db.scalars(select(Meeting).where(Meeting.company_id == company_id).order_by(Meeting.held_at.desc(), Meeting.id.desc())))
    people: dict[int, list[tuple[int, str]]] = {}
    if rows:
        for mid, cid, name in db.execute(
            select(MeetingPerson.meeting_id, Contact.id, Contact.full_name).join(Contact, Contact.id == MeetingPerson.contact_id)
            .where(MeetingPerson.meeting_id.in_([m.id for m in rows])).order_by(Contact.full_name)
        ):
            people.setdefault(mid, []).append((cid, name or "(no name)"))
    return [MeetingView(m.id, m.company_id, m.held_at, m.title, m.kind, MEETING_KIND_LABELS.get(m.kind, m.kind), m.notes, m.transcript,
                        m.actor, people.get(m.id, [])) for m in rows]


__all__ = ["MAX_TRANSCRIPT", "MeetingView", "add", "list_for", "remove", "update"]
