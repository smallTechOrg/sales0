"""SMA-214: read the Gmail of team members who connected it, and keep only the mail about our companies.

For each active member with a usable Gmail connection, threads that changed since the last scan are read (headers and
Gmail's snippet only; bodies are never fetched or stored). A message is kept only when the other party is one of our
people or writes from a company's own domain, AND that company is an enquiry or prospect in the pipeline:

* to / from a known contact            -> ``counted`` (shows in the metrics straight away)
* from the company's domain only       -> ``pending`` (a person confirms on the Metrics page before it counts)
* an inbound auto-reply or bounce      -> not kept (never a response)
* an inbound message we could not check (the AI check failed) -> ``pending``

Emails sent from sales0 and replies already tracked by the reply poller are skipped (they are counted from their own
records). The scan never changes the mailbox.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc
from sales0.config import Settings, get_settings
from sales0.db.models import AppMeta, Contact, ContactEmail, MailTouch, OutreachMessage, OutreachReply, Prospect, TeamMember
from sales0.db.engine import session_scope
from sales0.integrations.gmail.errors import GmailAuthError, GmailError, GmailNotFound
from sales0.integrations.gmail.threads import ThreadMessage
from sales0.llm import LLMClient
from sales0.logging import get_logger
from sales0.services import reply_classify
from sales0.services._common import now_or
from sales0.services.crm import companies
from sales0.services.crm.pipeline_match import FREE_MAIL
from sales0.services.team import connections

log = get_logger(__name__)

META_PREFIX = "mail_scan."
OVERLAP = timedelta(hours=1)
MAX_THREADS = 200
STATUSES = ("counted", "pending", "dismissed")


@dataclass
class ScanResult:
    member_id: int
    status: str = "ok"  # ok | skipped | error
    threads: int = 0
    counted: int = 0
    pending: int = 0
    ignored: int = 0
    error: str | None = None
    kept: list[int] = field(default_factory=list)


def _norm(addr: str | None) -> str:
    return (addr or "").strip().lower()


def _since(db: Session, member_id: int, now: datetime, settings: Settings) -> datetime:
    row = db.get(AppMeta, f"{META_PREFIX}{member_id}")
    if row is not None:
        try:
            return ensure_utc(datetime.fromisoformat(row.value)) - OVERLAP
        except ValueError:
            pass
    return now - timedelta(days=settings.reply_lookback_days)


def _mark(db: Session, member_id: int, now: datetime) -> None:
    key = f"{META_PREFIX}{member_id}"
    row = db.get(AppMeta, key)
    if row is None:
        db.add(AppMeta(key=key, value=now.isoformat()))
    else:
        row.value = now.isoformat()


def _known_ids(db: Session, ids: list[str]) -> set[str]:
    if not ids:
        return set()
    seen = set(db.scalars(select(MailTouch.gmail_message_id).where(MailTouch.gmail_message_id.in_(ids))))
    seen |= set(db.scalars(select(OutreachMessage.gmail_message_id).where(OutreachMessage.gmail_message_id.in_(ids))))
    seen |= set(db.scalars(select(OutreachReply.gmail_message_id).where(OutreachReply.gmail_message_id.in_(ids))))
    return seen


def contact_for(db: Session, email: str) -> Contact | None:
    """The live contact with this address (their main email or any extra one); a merged duplicate gives the survivor."""
    value = _norm(email)
    if "@" not in value:
        return None
    cid = db.scalar(select(ContactEmail.contact_id).where(func.lower(ContactEmail.email) == value).limit(1))
    if cid is None:
        cid = db.scalar(select(Contact.id).where(func.lower(Contact.email) == value).order_by(Contact.id).limit(1))
    contact = db.get(Contact, cid) if cid is not None else None
    hops = 0
    while contact is not None and contact.merged_into_id is not None and hops < 5:
        contact, hops = db.get(Contact, contact.merged_into_id), hops + 1
    return contact


def _prospect_for(db: Session, company_id: int | None, contact_id: int | None) -> Prospect | None:
    """The pipeline entry the mail is about: the person's own prospect, else the company's (open first, newest)."""
    if contact_id is not None:
        p = db.scalar(select(Prospect).where(Prospect.contact_id == contact_id).order_by(Prospect.id.desc()).limit(1))
        if p is not None:
            return p
    if company_id is None:
        return None
    rows = list(db.scalars(select(Prospect).where(Prospect.company_id == company_id).order_by(Prospect.updated_at.desc(), Prospect.id.desc())))
    return next((p for p in rows if p.status == "open"), rows[0] if rows else None)


@dataclass(frozen=True)
class Match:
    address: str
    company_id: int
    contact_id: int | None
    prospect_id: int
    exact: bool


def match(db: Session, addresses: list[str]) -> Match | None:
    """The first address that is one of our people (exact), else the first from a company's own domain."""
    for a in addresses:
        c = contact_for(db, a)
        if c is None:
            continue
        p = _prospect_for(db, c.company_id, c.id)
        if p is not None and (c.company_id or p.company_id):
            return Match(a, c.company_id or p.company_id, c.id, p.id, True)
    for a in addresses:
        domain = _norm(a).rsplit("@", 1)[-1].removeprefix("www.")
        if not domain or domain in FREE_MAIL or "@" not in a:
            continue
        company = companies.by_domain(db, domain)
        if company is None:
            continue
        p = _prospect_for(db, company.id, None)
        if p is not None:
            return Match(a, company.id, None, p.id, False)
    return None


def _inbound_check(db: Session, llm: LLMClient | None, msg: ThreadMessage) -> tuple[str, str]:
    """('human' | 'ignore' | 'unsure', reason). Headers decide auto-replies and bounces; else the reply classifier."""
    by_headers = reply_classify.classify_by_headers(msg)
    if by_headers is not None:
        return ("ignore" if by_headers.kind != "human" else "human"), by_headers.reason
    try:
        verdict = reply_classify.classify_with_llm(db, llm, msg)
    except Exception as exc:  # noqa: BLE001 - AI unavailable or over budget: a person decides
        return "unsure", f"could not check whether it was an auto-reply ({type(exc).__name__})"
    return ("human" if verdict.kind == "human" else "ignore"), verdict.reason


def ingest(db: Session, member_id: int, own: set[str], msg: ThreadMessage, llm: LLMClient | None, result: ScanResult) -> MailTouch | None:
    """Keep one message if it is about a pipeline company (see the module docstring); None when it is not kept."""
    outbound = _norm(msg.from_addr) in own
    others = [a for a in (*msg.to_addrs, *msg.cc_addrs) if _norm(a) not in own] if outbound else [msg.from_addr]
    hit = match(db, [_norm(a) for a in others if a])
    if hit is None:
        return None
    status, reason = ("counted", "to one of our contacts") if hit.exact else ("pending", "the company's email domain, not a known contact")
    if not outbound:
        verdict, why = _inbound_check(db, llm, msg)
        if verdict == "ignore":
            result.ignored += 1
            return None
        if verdict == "unsure":
            status, reason = "pending", why
        elif hit.exact:
            reason = "from one of our contacts"
    row = MailTouch(
        member_id=member_id, gmail_message_id=msg.id, gmail_thread_id=msg.thread_id, direction="outbound" if outbound else "inbound",
        address=hit.address[:254], company_id=hit.company_id, contact_id=hit.contact_id, prospect_id=hit.prospect_id,
        subject=" ".join((msg.subject or "").split())[:200], happened_at=ensure_utc(msg.date), status=status, reason=reason[:200],
    )
    db.add(row)
    db.flush()
    if status == "counted":
        result.counted += 1
    else:
        result.pending += 1
    result.kept.append(row.id)
    return row


def scan_member(member_id: int, *, llm: LLMClient | None = None, now: datetime | None = None, settings: Settings | None = None) -> ScanResult:
    """One scan of one member's mailbox. Never raises on Gmail trouble: it comes back in the result."""
    settings = settings or get_settings()
    stamp = now_or(now)
    result = ScanResult(member_id)
    with session_scope() as db:
        view = connections.connection_status(db, member_id)
        member = db.get(TeamMember, member_id)
        if member is None or not member.active or not view.usable:
            result.status = "skipped"
            return result
        aliases = {_norm(a) for a in settings.reply_own_aliases.replace(";", ",").split(",")}
        own = ({_norm(member.email), _norm(view.email)} | aliases) - {""}
        since = _since(db, member_id, stamp, settings)
    try:
        client = connections.client_for_member(member_id)
        thread_ids = client.list_threads_with_new_messages(since, limit=MAX_THREADS)
        with session_scope() as db:  # threads of emails sent from sales0 belong to the reply poller (counted there)
            tracked = set(db.scalars(select(OutreachMessage.gmail_thread_id).where(OutreachMessage.gmail_thread_id.in_(thread_ids)))) if thread_ids else set()
        for tid in thread_ids:
            if tid in tracked:
                continue
            try:
                thread = client.get_thread(tid)
            except GmailNotFound:
                continue
            result.threads += 1
            with session_scope() as db:
                fresh = [m for m in thread if ensure_utc(m.date) > since]
                known = _known_ids(db, [m.id for m in fresh])
                for m in fresh:
                    if m.id not in known:
                        ingest(db, member_id, own, m, llm, result)
    except GmailAuthError as exc:
        connections.record_failure(member_id, exc)
        result.status, result.error = "error", f"Gmail rejected the credentials: {exc}"[:300]
        return result
    except GmailError as exc:
        result.status, result.error = "error", f"Gmail error: {exc}"[:300]
        return result
    with session_scope() as db:
        _mark(db, member_id, stamp)
    log.info("mail_scan_done", member_id=member_id, threads=result.threads, counted=result.counted, pending=result.pending)
    return result


def scan_all(*, llm: LLMClient | None = None, now: datetime | None = None, settings: Settings | None = None,
             deadline: float | None = None) -> list[ScanResult]:
    """Scan every active member who connected Gmail. One member's failure never stops the others."""
    with session_scope() as db:
        ids = list(db.scalars(select(TeamMember.id).where(TeamMember.active.is_(True)).order_by(TeamMember.id)))
    out = []
    for mid in ids:
        if deadline is not None and time.monotonic() > deadline:
            break  # hosted time budget used: the next cycle carries on from each member's own mark
        try:
            out.append(scan_member(mid, llm=llm, now=now, settings=settings))
        except Exception:  # noqa: BLE001
            log.exception("mail_scan_member_crashed", member_id=mid)
    return out


# ----------------------------------------------------------------------------- confirm / ignore (Metrics page)
def pending(db: Session, limit: int = 50) -> list[MailTouch]:
    return list(db.scalars(select(MailTouch).where(MailTouch.status == "pending").order_by(MailTouch.happened_at.desc()).limit(limit)))


def pending_count(db: Session) -> int:
    return int(db.scalar(select(func.count(MailTouch.id)).where(MailTouch.status == "pending")) or 0)


def decide(db: Session, touch_id: int, *, count: bool, by: str, now: datetime | None = None) -> MailTouch | None:
    row = db.get(MailTouch, touch_id)
    if row is None:
        return None
    row.status = "counted" if count else "dismissed"
    row.decided_by = (by or "")[:80] or None
    row.decided_at = now_or(now)
    db.flush()
    return row


def counted(db: Session):  # type: ignore[no-untyped-def]
    """(direction, prospect_id, company_id, contact_id, happened_at) of every counted email."""
    return db.execute(select(MailTouch.direction, MailTouch.prospect_id, MailTouch.company_id, MailTouch.contact_id, MailTouch.happened_at)
                      .where(MailTouch.status == "counted", or_(MailTouch.prospect_id.is_not(None), MailTouch.company_id.is_not(None)))).all()


__all__ = ["ScanResult", "counted", "decide", "ingest", "match", "pending", "pending_count", "scan_all", "scan_member"]
