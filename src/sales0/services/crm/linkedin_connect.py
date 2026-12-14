"""SMA-214: "Connected on LinkedIn", per person; SMA-208 / 222: per team member - a person can be connected to several
teammates, and the company page shows each of them (an initial bubble).

The weekly "Connections added" count reads this checkbox (the day it was ticked), never a connection request: a request
or an InMail alone does not mean we are connected. When a follow-up log or a note shows a LinkedIn *direct message*
with the person (only possible once connected), the person is *suggested* as connected; a team member confirms with
one click (or dismisses it, and it is not suggested again).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.db.models import ActivityEvent, Contact, ContactLinkedInConnection, FollowUpNote, TeamMember
from sales0.db.models.analytics import MIN_CONFIDENCE
from sales0.services._common import not_found, now_or

# a request / InMail is not a connection; a DM (a message, a reply, a chat on LinkedIn) only happens once connected
_NOT_A_DM = re.compile(r"connection request|connect(ion)? (request|invite|invitation)|sent (an? )?(invite|invitation|request)|"
                       r"\binmail\b|request to connect|invited to connect|pending (invite|request)", re.I)
_DM = re.compile(r"\b(dms?|dm'?e?d|direct message|messaged|message[ds]?|chat(ted)?|replied|reply|wrote|texted|conversation)\b", re.I)


def is_dm(text: str) -> bool:
    """True when the text says a LinkedIn message was exchanged (and is not only a connection request or an InMail)."""
    t = text or ""
    rest = _NOT_A_DM.sub(" ", t)
    if re.search(r"\binmail\b", t, re.I) and not re.search(r"\brepl(y|ied)\b", rest, re.I):
        return False  # an InMail (even "an InMail message") is not a sign of a connection, unless they replied
    return bool(_DM.search(rest))


def _live(db: Session, contact_id: int | None) -> Contact | None:
    c = db.get(Contact, contact_id) if contact_id else None
    hops = 0
    while c is not None and c.merged_into_id is not None and hops < 5:
        c, hops = db.get(Contact, c.merged_into_id), hops + 1
    return c


@dataclass(frozen=True)
class Connection:
    member_id: int | None
    name: str
    at: datetime

    @property
    def initials(self) -> str:
        parts = [w for w in re.split(r"[\s.]+", self.name) if w and w[0].isalnum()]
        return "".join(w[0] for w in parts[:2]).upper() or "?"


def connections(db: Session, contact_ids: list[int]) -> dict[int, list[Connection]]:
    """{contact id: the team members connected with that person on LinkedIn, first connected first}."""
    if not contact_ids:
        return {}
    out: dict[int, list[Connection]] = {}
    rows = db.execute(select(ContactLinkedInConnection.contact_id, ContactLinkedInConnection.member_id, TeamMember.name,
                             ContactLinkedInConnection.connected_at)
                      .outerjoin(TeamMember, TeamMember.id == ContactLinkedInConnection.member_id)
                      .where(ContactLinkedInConnection.contact_id.in_(contact_ids))
                      .order_by(ContactLinkedInConnection.connected_at, ContactLinkedInConnection.id))
    for cid, mid, name, at in rows:
        out.setdefault(cid, []).append(Connection(mid, name or "Team (before teammates were recorded)", at))
    return out


def _sync(db: Session, c: Contact) -> None:
    """Keep the person's own flag in step: connected when any teammate is, since the first connection."""
    first = db.scalar(select(ContactLinkedInConnection.connected_at).where(ContactLinkedInConnection.contact_id == c.id)
                      .order_by(ContactLinkedInConnection.connected_at).limit(1))
    c.linkedin_connected, c.linkedin_connected_at = first is not None, first


def set_connected(db: Session, contact_id: int, connected: bool, *, member_id: int | None = None,
                  now: datetime | None = None) -> Contact:
    """Record (or remove) the connection between one team member (``None`` = not recorded who) and the person."""
    c = db.get(Contact, contact_id)
    if c is None:
        raise not_found()
    row = db.scalar(select(ContactLinkedInConnection).where(
        ContactLinkedInConnection.contact_id == contact_id,
        ContactLinkedInConnection.member_id.is_(None) if member_id is None else ContactLinkedInConnection.member_id == member_id))
    if connected and row is None:
        db.add(ContactLinkedInConnection(contact_id=contact_id, member_id=member_id, connected_at=now_or(now)))
    elif not connected and row is not None:
        db.delete(row)
    db.flush()
    _sync(db, c)
    c.linkedin_suggested_on, c.linkedin_suggested_why = None, None
    db.flush()
    return c


def dismiss(db: Session, contact_id: int) -> Contact:
    c = db.get(Contact, contact_id)
    if c is None:
        raise not_found()
    c.linkedin_suggested_on, c.linkedin_suggested_why = None, None
    c.linkedin_suggest_dismissed = True
    db.flush()
    return c


def _evidence(db: Session, company_id: int | None) -> list[tuple[int, date, str]]:
    """(contact_id, day, why) of every LinkedIn DM seen in a follow-up log or read from a note."""
    out: list[tuple[int, date, str]] = []
    q = select(FollowUpNote.contact_id, FollowUpNote.happened_on, FollowUpNote.how, FollowUpNote.mediums, FollowUpNote.raw_text,
               FollowUpNote.notes).where(FollowUpNote.contact_id.is_not(None), FollowUpNote.how != "review")
    if company_id is not None:
        q = q.where(FollowUpNote.company_id == company_id)
    for cid, on, how, mediums, raw, notes in db.execute(q):
        if "linkedin" not in f"{how or ''},{mediums or ''}".lower():
            continue
        text = f"{raw or ''} {notes or ''}"
        if is_dm(text):
            out.append((cid, on, f"follow-up log on {on:%d %b %Y}: LinkedIn message"))
    q2 = select(ActivityEvent.contact_id, ActivityEvent.happened_on, ActivityEvent.direction, ActivityEvent.event_type).where(
        ActivityEvent.contact_id.is_not(None), ActivityEvent.channel == "linkedin", ActivityEvent.confidence >= MIN_CONFIDENCE,
        ((ActivityEvent.direction == "outbound") & (ActivityEvent.event_type == "follow_up"))
        | ((ActivityEvent.direction == "inbound") & ActivityEvent.event_type.in_(("reply", "interest"))))
    if company_id is not None:
        q2 = q2.where(ActivityEvent.company_id == company_id)
    for cid, on, direction, _kind in db.execute(q2):
        what = "LinkedIn message sent" if direction == "outbound" else "LinkedIn reply"
        out.append((cid, on, f"note on {on:%d %b %Y}: {what}"))
    return out


def suggest(db: Session, company_id: int | None = None) -> int:
    """Mark people with a logged LinkedIn DM as suggested (unless connected or dismissed). Returns how many are new."""
    n = 0
    for cid, on, why in sorted(_evidence(db, company_id), key=lambda e: e[1]):
        c = _live(db, cid)
        if c is None or c.linkedin_connected or c.linkedin_suggest_dismissed or c.linkedin_suggested_on is not None:
            continue
        c.linkedin_suggested_on, c.linkedin_suggested_why = on, why[:200]
        n += 1
    if n:
        db.flush()
    return n


__all__ = ["Connection", "connections", "dismiss", "is_dm", "set_connected", "suggest"]
