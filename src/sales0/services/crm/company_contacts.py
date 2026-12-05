"""SMA-124: a company's own email / phone stay on the company, apart from its people.

* :func:`is_company_itself` - "the person" is really the company (no name, or the company's own name).
* :func:`fill` - put an email / phone on the company (empty fields only; a person's edit is never overwritten).
* :func:`move_company_only_people` - the one-off clean-up of existing data: a "person" that is only the company's details
  (no name or the company's name, no LinkedIn profile, no title, nothing ever done with them) is folded into the company
  and removed. Anyone with activity (notes, follow-ups, e-mails, replies) is left alone.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from sales0.db.models import (
    ActivityEvent, AppMeta, Company, Contact, ContactEmail, ContactLink, ContactPhone, ContactTag, Enquiry, FollowUp, FollowUpNote,
    OutreachMessage, Prospect, TimelineEvent,
)
from sales0.logging import get_logger
from sales0.services._common import now_or
from sales0.services.crm import _keys, timeline
from sales0.services.crm.actor import SYSTEM

log = get_logger("sales0.crm.company_contacts")

MOVED_KEY = "company_contacts_moved_v1"
# timeline kinds that are only bookkeeping, not something done with the person
_BOOKKEEPING = ("created", "contact_linked", "contact_merged", "import", "sheet_created", "sheet_updated", "sheet_removed",
                "sheet_restored", "sheet_status", "note")


# the local parts of a shared, role mailbox (info@acme.com) - a company's address, not a person's
ROLE_MAILBOXES = frozenset({
    "info", "contact", "contactus", "hello", "hi", "enquiry", "enquiries", "inquiry", "inquiries", "sales", "support", "office",
    "admin", "hr", "careers", "career", "jobs", "recruitment", "hiring", "training", "learning", "ld", "lnd", "team", "mail",
    "connect", "business", "bd", "marketing", "partnerships", "partner", "accounts", "billing", "help", "general", "corporate",
})


def is_role_address(email: str | None) -> bool:
    """``info@acme.com``-style shared mailboxes (no person behind them)."""
    addr = _keys.first_email(email)
    if not addr:
        return False
    local = addr.split("@", 1)[0].lower()
    return local.replace(".", "").replace("-", "").replace("_", "") in ROLE_MAILBOXES


def is_company_itself(person_name: str | None, company: Company | None) -> bool:
    """True when the "person" is really the company: no name at all, or exactly the company's name."""
    key = _keys.name_key(person_name)
    return not key or (company is not None and key == company.name_key)


def fill(db: Session, company: Company, *, email: str | None = None, phone: str | None = None) -> list[str]:
    """Put the email / phone on the company where it has none yet. Returns the fields set."""
    set_: list[str] = []
    addr = _keys.first_email(email)
    if addr and not company.email:
        company.email = addr[:254]
        set_.append("email")
    tel = _keys.collapse(phone or "")[:50] or None
    if tel and not company.phone:
        company.phone = tel
        set_.append("phone")
    if set_:
        db.flush()
    return set_


def _has_activity(db: Session, c: Contact, emails: list[str]) -> bool:
    checks = (
        select(FollowUpNote.id).where(FollowUpNote.contact_id == c.id),
        select(FollowUp.id).where(FollowUp.contact_id == c.id),
        select(ActivityEvent.id).where(ActivityEvent.contact_id == c.id),
        select(TimelineEvent.id).where(TimelineEvent.contact_id == c.id, TimelineEvent.kind.not_in(_BOOKKEEPING)),
    )
    if any(db.scalar(q.limit(1)) is not None for q in checks):
        return True
    for addr in emails:
        if db.scalar(select(OutreachMessage.id).where(func.lower(OutreachMessage.to_addrs).contains(addr.lower())).limit(1)):
            return True
    return False


def _candidates(db: Session) -> list[tuple[Contact, Company]]:
    rows = db.execute(
        select(Contact, Company).join(Company, Company.id == Contact.company_id)
        .where(Contact.merged_into_id.is_(None), Contact.linkedin_slug.is_(None),
               or_(Contact.title.is_(None), Contact.title == ""))
    ).all()
    out = []
    for c, co in rows:
        if _keys.name_key(c.full_name):
            if is_company_itself(c.full_name, co):  # a "person" named exactly as the company
                out.append((c, co))
            continue
        # no name: the company's only when it holds a role mailbox (info@...) or just a phone, never a person's address
        emails = list(db.scalars(select(ContactEmail.email).where(ContactEmail.contact_id == c.id))) or ([c.email] if c.email else [])
        if all(is_role_address(e) for e in emails):
            out.append((c, co))
    return out


def move_company_only_people(db: Session, *, now: datetime | None = None, force: bool = False) -> int:
    """Fold the company-only "people" into their company (once per database unless ``force``). Returns how many."""
    if not force and db.get(AppMeta, MOVED_KEY) is not None:
        return 0
    stamp = now_or(now)
    moved = 0
    by_company: dict[int, list[tuple[Contact, Company, list[str], list[str]]]] = {}
    for c, co in _candidates(db):
        emails = [e for e in db.scalars(select(ContactEmail.email).where(ContactEmail.contact_id == c.id))] or ([c.email] if c.email else [])
        phones = [p for p in db.scalars(select(ContactPhone.phone).where(ContactPhone.contact_id == c.id))] or ([c.phone] if c.phone else [])
        if not _has_activity(db, c, emails):
            by_company.setdefault(co.id, []).append((c, co, emails, phones))
    for group in by_company.values():
        co = group[0][1]
        # never lose a detail: everything must fit in the company's one email / one phone (empty there, or the same);
        # when this company's "people" disagree, a person sorts them out
        all_emails = {e.lower() for _c, _co, es, _ps in group for e in es} | ({co.email.lower()} if co.email else set())
        all_phones = {_keys.collapse(p) for _c, _co, _es, ps in group for p in ps} | ({_keys.collapse(co.phone)} if co.phone else set())
        if len(all_emails) > 1 or len(all_phones) > 1:
            continue
        for c, co, emails, phones in group:
            email, phone = (emails[0] if emails else None), (phones[0] if phones else None)
            fill(db, co, email=email, phone=phone)
            moved += _fold(db, c, co, email, phone, stamp)
    if not force:
        db.add(AppMeta(key=MOVED_KEY, value=str(moved)))
    db.flush()
    if moved:
        log.info("company_contacts_moved", moved=moved)
    return moved


def _fold(db: Session, c: Contact, co: Company, email: str | None, phone: str | None, stamp: datetime) -> int:
    for model in (Prospect, Enquiry, FollowUpNote, TimelineEvent, ActivityEvent):
        db.execute(update(model).where(model.contact_id == c.id).values(contact_id=None))
    for model in (ContactEmail, ContactPhone, ContactTag, ContactLink):
        db.execute(delete(model).where(model.contact_id == c.id))
    db.execute(update(Contact).where(Contact.merged_into_id == c.id).values(merged_into_id=None))
    name = c.full_name or "(no name)"
    db.delete(c)
    db.flush()
    timeline.add_event(db, subject_type="company", subject_id=co.id, company_id=co.id, kind="note", actor=SYSTEM, occurred_at=stamp,
                       body=f"Company contact details kept on the company, not as a person ({name}: "
                            f"{', '.join(x for x in (email, phone) if x) or 'no details'}).",
                       data={"system": True, "sma": 124, "email": email, "phone": phone})
    return 1


__all__ = ["fill", "is_company_itself", "is_role_address", "move_company_only_people"]
