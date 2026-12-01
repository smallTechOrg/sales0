"""Read-only overview of the outreach e-mails: how many are waiting / sent / replied / failed, with a bounded list of each.

Metadata only (what the Outbox list shows): never the e-mail body. Used by the MCP ``outreach_status`` tool.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from sales0.db.models import Company, OutreachMessage, Prospect, TeamMember

# bucket -> (what is in it, the date a date range is read against and it is sorted by, newest first)
BUCKETS = {
    "waiting": ((OutreachMessage.state.in_(("draft", "edited", "approved")),), OutreachMessage.created_at),
    "sent": ((OutreachMessage.state == "sent",), OutreachMessage.sent_at),
    "replied": ((OutreachMessage.state == "sent", OutreachMessage.reply_status == "replied"), OutreachMessage.last_reply_at),
    "failed": ((OutreachMessage.state == "failed",), OutreachMessage.updated_at),
}


@dataclass(frozen=True)
class OutboxRow:
    id: int
    state: str
    subject: str
    owner_name: str | None
    to_addrs: str
    created_at: datetime
    sent_at: datetime | None
    reply_status: str
    last_reply_at: datetime | None
    is_follow_up: bool
    company_id: int | None
    company_name: str | None


@dataclass(frozen=True)
class OutboxBucket:
    total: int
    items: list[OutboxRow]


def status_overview(
    db: Session, *, member_id: int | None = None, since: datetime | None = None, until: datetime | None = None, limit: int = 20,
) -> dict[str, OutboxBucket]:
    """Every member's messages (or one member's), per bucket; ``since`` / ``until`` (exclusive) bound the bucket's date."""
    out: dict[str, OutboxBucket] = {}
    for name, (conds, dated) in BUCKETS.items():
        stmt = select(OutreachMessage).where(*conds)
        if member_id is not None:
            stmt = stmt.where(OutreachMessage.member_id == member_id)
        if since is not None:
            stmt = stmt.where(dated >= since)
        if until is not None:
            stmt = stmt.where(dated < until)
        total = int(db.scalar(select(func.count()).select_from(stmt.subquery())) or 0)
        rows = list(db.scalars(stmt.order_by(dated.desc(), OutreachMessage.id.desc()).limit(limit)))
        out[name] = OutboxBucket(total=total, items=_rows(db, rows))
    return out


def _rows(db: Session, rows: list[OutreachMessage]) -> list[OutboxRow]:
    if not rows:
        return []
    owners = dict(db.execute(select(TeamMember.id, TeamMember.name).where(TeamMember.id.in_({m.member_id for m in rows}))).all())
    pids = {m.prospect_id for m in rows if m.prospect_id and not m.company_id}
    via_prospect = dict(db.execute(select(Prospect.id, Prospect.company_id).where(Prospect.id.in_(pids))).all()) if pids else {}
    company_of = {m.id: m.company_id or via_prospect.get(m.prospect_id) for m in rows}
    cids = {c for c in company_of.values() if c}
    names = dict(db.execute(select(Company.id, Company.name).where(Company.id.in_(cids))).all()) if cids else {}
    return [
        OutboxRow(
            id=m.id, state=m.state, subject=m.subject, owner_name=owners.get(m.member_id), to_addrs=m.to_addrs,
            created_at=m.created_at, sent_at=m.sent_at, reply_status=m.reply_status, last_reply_at=m.last_reply_at,
            is_follow_up=m.follow_up_of_id is not None or m.follow_up_id is not None,
            company_id=company_of[m.id], company_name=names.get(company_of[m.id]),
        )
        for m in rows
    ]


__all__ = ["BUCKETS", "OutboxBucket", "OutboxRow", "status_overview"]
