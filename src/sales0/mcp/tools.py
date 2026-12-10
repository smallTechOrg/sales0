"""The read-only MCP tools (the write tools are in ``write_tools.py``). Each one wraps an EXISTING service query and returns a small, bounded, plain dict.

Privacy decisions (sales0 sends from each person's own Gmail): no email/message bodies, no reply text, no OAuth data,
no tokens, no LinkedIn post text. Contact e-mail addresses, phone numbers and personal LinkedIn links are returned ONLY
when the caller passes ``include_contact_details: true`` (default false); free text (notes, activity) has e-mail
addresses and phone numbers masked otherwise. Outreach e-mails are metadata only (subject, state, dates, sender name).
No read tool declares ``audience`` / ``conversation`` / ``asker_slack_id``, so Zer0 injects nothing: the answers are
the same for every asker. Every company / person / follow-up / e-mail carries an absolute ``url`` into the web app when
``SALES0_PUBLIC_URL`` is set (see docs/mcp.md).
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy.orm import Session

from sales0.clock import ensure_utc, utcnow
from sales0.config import get_settings
from sales0.db.models.enums_crm import COMPANY_STAGES, LEAD_STAGES, PROSPECT_SOURCES, PROSPECT_STAGES
from sales0.errors import DomainError
from sales0.services.crm import companies, followups, lifecycle, pipeline, priority
from sales0.services.outreach import overview
from sales0.services.team import members

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
TEXT_MAX = 200
DETAIL_MAX = 500  # the single-company tool: notes and activity text
PEOPLE_MAX = 25
SUB_LIST_MAX = 10  # open follow-ups, e-mails, enquiries inside the single-company result
HISTORY_MAX = 20
PRIORITIES = tuple(k for k, _ in priority.FILTER_CHOICES)  # high | medium | low | none
STAGE_HISTORY_KINDS = ("created", "stage_change", "lead_created", "lead_stage", "client_created")
_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PHONE_RE = re.compile(r"\+?\d[\d\s().-]{7,}\d")


class ToolError(Exception):
    """Bad arguments: becomes an ``isError: true`` tool result."""


# ---------------------------------------------------------------------- arguments
def _limit(args: dict[str, Any]) -> int:
    raw = args.get("limit", DEFAULT_LIMIT)
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise ToolError(f"limit must be an integer from 1 to {MAX_LIMIT}")
    return min(raw, MAX_LIMIT)


def _opt_str(args: dict[str, Any], key: str) -> str | None:
    value = args.get(key)
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ToolError(f"{key} must be a string")
    return value.strip()[:100] or None


def _choice(args: dict[str, Any], key: str, valid: tuple[str, ...]) -> str | None:
    value = _opt_str(args, key)
    if value is not None and value not in valid:
        raise ToolError(f"{key} must be one of: {', '.join(valid)}")
    return value


def _flag(args: dict[str, Any], key: str) -> bool:
    value = args.get(key, False)
    if not isinstance(value, bool):
        raise ToolError(f"{key} must be true or false")
    return value


def _day(args: dict[str, Any], key: str) -> date | None:
    """A single calendar day (YYYY-MM-DD), e.g. a write tool's new due date."""
    value = _opt_str(args, key)
    if value is None:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{key} must be a date like 2026-01-31") from None


def _day_start(d: date) -> datetime:
    """Midnight at the start of day ``d`` in the team's time zone, in UTC."""
    return ensure_utc(datetime.combine(d, time.min, tzinfo=get_settings().tz))


def _instant(args: dict[str, Any], key: str) -> datetime | None:
    """An ISO 8601 date (midnight, team time zone) or date-time (no offset = team time zone) as a UTC instant."""
    value = _opt_str(args, key)
    if value is None:
        return None
    try:
        if len(value) == 10:
            return _day_start(date.fromisoformat(value))
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ToolError(f"{key} must be an ISO 8601 date or date-time, like 2026-01-31 or 2026-01-31T09:00:00+05:30") from None
    return ensure_utc(moment if moment.tzinfo else moment.replace(tzinfo=get_settings().tz))


# Date filters renamed for the agent standard (SMA-121). A caller still sending an old name gets an error naming the new
# one (web/routes/mcp.py) instead of an unfiltered answer.
RENAMED_ARGS = {"date_from": "from", "date_to": "to", "due_from": "from", "due_to": "to"}


def renamed_args_error(args: dict[str, Any], allowed: set[str]) -> str | None:
    old = [k for k, new in RENAMED_ARGS.items() if k in args and new in allowed and k not in allowed]
    if not old:
        return None
    return "renamed arguments: " + ", ".join(f"{k} -> {RENAMED_ARGS[k]}" for k in old) + " (ISO date or date-time; `to` is exclusive)"


def _range(args: dict[str, Any]) -> tuple[datetime | None, datetime | None]:
    """The ``from`` (inclusive) / ``to`` (exclusive) filter as UTC instants (agent standard: ``to`` is exclusive)."""
    since, until = _instant(args, "from"), _instant(args, "to")
    if since and until and since >= until:
        raise ToolError("from must be before to (to is exclusive: for 'up to and including 31 Jan' pass to=<1 Feb>)")
    return since, until


def _owner(db: Session, args: dict[str, Any], key: str = "owner") -> int | None:
    """A team member's id from their name (or id); unknown or ambiguous names are an error that lists the team."""
    value = _opt_str(args, key)
    if value is None:
        return None
    team = members.list_members(db)
    want = value.casefold()
    hits = [m for m in team if m.name.casefold() == want or str(m.id) == value]
    hits = hits or [m for m in team if want in m.name.casefold()]
    if len(hits) != 1:
        names = ", ".join(m.name for m in team if m.active) or "(nobody yet)"
        raise ToolError(f"{key}: {'no' if not hits else 'more than one'} team member matches {value!r}. Team members: {names}")
    return hits[0].id


# ---------------------------------------------------------------------- output helpers
def _mask(text: str) -> str:
    text = _EMAIL_RE.sub("[email hidden]", text)
    return _PHONE_RE.sub(lambda m: "[phone hidden]" if sum(c.isdigit() for c in m.group()) >= 10 else m.group(), text)


def _clip(text: str | None, n: int = TEXT_MAX, *, raw: bool = False) -> str | None:
    """One line, at most ``n`` characters, contact details masked unless ``raw``."""
    if not text:
        return None
    text = " ".join(text.split())
    if not raw:
        text = _mask(text)
    return text if len(text) <= n else text[: n - 1] + "…"


def _iso(value: datetime | None) -> str | None:
    return ensure_utc(value).isoformat(timespec="seconds") if value else None


def _url(path: str | None) -> str | None:
    """Absolute link into the web app, or None when SALES0_PUBLIC_URL is not configured."""
    base = (get_settings().public_url or "").rstrip("/")
    return f"{base}{path}" if base and path else None


def _linked(row: dict[str, Any], path: str | None) -> dict[str, Any]:
    """``row`` plus its ``url`` (the field is omitted when there is no base URL or no page)."""
    url = _url(path)
    return {**row, "url": url} if url else row


def _company_path(company_id: int | None) -> str | None:
    return f"/companies/{company_id}" if company_id else None


def _follow_up(f: Any) -> dict[str, Any]:
    row = {
        "id": f.id, "prospect_id": f.prospect_id, "lead_id": f.lead_id, "company_id": f.company_id, "who": f.who,
        "kind": f.kind_label, "due_on": f.due_on.isoformat(), "overdue": f.overdue, "planned_channel": f.planned_channel,
        "assignee": f.assignee_name, "contact": _clip(f.contact_name),  # a nameless contact shows as its e-mail: masked
        "review_status": f.review_status, "note": _clip(f.note),
    }
    if f.draft_message_id:
        row["email_draft"] = _linked({"id": f.draft_message_id, "state": f.draft_state}, f"/outreach/messages/{f.draft_message_id}")
    return _linked(row, _company_path(f.company_id))


# ---------------------------------------------------------------------- tools
def pipeline_summary(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    s = pipeline.summary(db)
    return _linked({
        "prospects_by_stage": s.prospects_by_stage,
        "open_leads_by_stage": s.leads_by_stage,
        "closed_last_90_days": s.closed_recent,
        "clients_active": s.clients_active,
        "clients_legacy": s.clients_legacy,
        "follow_ups_due_today": s.due_today,
        "follow_ups_overdue": s.overdue,
    }, "/pipeline")


def list_pipeline(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    kind = args.get("kind", "prospects")
    if kind not in ("prospects", "leads"):
        raise ToolError("kind must be 'prospects' or 'leads'")
    stage = _choice(args, "stage", PROSPECT_STAGES if kind == "prospects" else LEAD_STAGES)
    limit = _limit(args)
    since, until = _range(args)
    board = pipeline.board(
        db, kind=kind, q=_opt_str(args, "q"), per_column=limit, priority_filter=_choice(args, "priority", PRIORITIES),
        source=_choice(args, "source", PROSPECT_SOURCES), owner_member_id=_owner(db, args), since=since, until=until,
    )
    columns = []
    for col in board.columns:
        if stage is not None and col.stage != stage:
            continue
        cards = []
        for c in col.cards[:limit]:
            if kind == "prospects":
                card = {
                    "id": c.id, "name": c.name, "company": c.company_name, "company_id": c.company_id, "priority": c.priority,
                    "source": c.source, "added_on": c.created_at.date().isoformat(),
                    "contacted_at": c.contacted_at.date().isoformat() if c.contacted_at else None,
                    "responded": c.responded_at is not None,
                    "next_follow_up_on": c.next_follow_up_on.isoformat() if c.next_follow_up_on else None,
                    "flags": [f.kind for f in c.flags],
                }
            else:
                card = {
                    "id": c.id, "prospect": c.prospect_name, "company": c.company_name, "company_id": c.company_id,
                    "priority": c.priority, "opened_at": c.opened_at.date().isoformat(),
                    "meeting_at": c.meeting_at.isoformat() if c.meeting_at else None,
                    "proposal_sent_on": c.proposal_sent_on.isoformat() if c.proposal_sent_on else None,
                    "value_estimate": c.value_estimate, "days_since_activity": c.days_since_activity,
                    "outcome_note": _clip(c.outcome_note), "flags": [f.kind for f in c.flags],
                }
            cards.append(_linked(card, _company_path(c.company_id)))
        columns.append({"stage": col.stage, "label": col.label, "total": col.total, "shown": len(cards),
                        "truncated": col.total > len(cards), "cards": cards})
    return _linked({
        "kind": kind, "total": sum(c["total"] for c in columns), "truncated": any(c["truncated"] for c in columns),
        "columns": columns,
    }, f"/pipeline?tab={kind}")


def due_follow_ups(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    limit = _limit(args)
    since, until = _range(args)
    panel = followups.list_due(db, member_id=_owner(db, args))

    def kept(rows: list[Any]) -> list[Any]:
        # a follow-up is due for a whole day: kept when that day overlaps [from, to)
        return [f for f in rows if (since is None or _day_start(f.due_on + timedelta(days=1)) > since)
                and (until is None or _day_start(f.due_on) < until)]

    overdue, due_today = kept(panel.overdue), kept(panel.due_today)
    return {
        "total": len(overdue) + len(due_today), "truncated": len(overdue) > limit or len(due_today) > limit,
        "overdue_total": len(overdue), "due_today_total": len(due_today),
        "overdue": [_follow_up(f) for f in overdue[:limit]],
        "due_today": [_follow_up(f) for f in due_today[:limit]],
    }


def search_companies(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    limit = _limit(args)
    since, until = _range(args)
    page = companies.list_companies(
        db, q=_opt_str(args, "q"), page_size=limit, stage=_choice(args, "stage", COMPANY_STAGES),
        owner_member_id=_owner(db, args), priority_filter=_choice(args, "priority", PRIORITIES), since=since, until=until,
    )
    return _linked({
        "total": page.total,
        "truncated": page.total > len(page.items),
        "companies": [
            _linked({
                "id": c.id, "name": c.name, "website": c.website, "city": c.city, "stage": c.stage, "status": c.sub_status,
                "closed_as": c.off_ramp, "priority": c.priority, "prospects": c.prospects, "clients": c.clients,
                "contacts": c.contacts, "enquiries": c.enquiries, "open_follow_ups": c.open_follow_ups,
                "offerings": c.offerings[:SUB_LIST_MAX],
            }, _company_path(c.id))
            for c in page.items
        ],
    }, "/companies")


def _find_company(db: Session, args: dict[str, Any]) -> int:
    raw, name = args.get("company_id"), _opt_str(args, "name")
    if raw is not None:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
            raise ToolError("company_id must be a positive integer (see search_companies)")
        return raw
    if name is None:
        raise ToolError("Give company_id or name")
    page = companies.list_companies(db, q=name, page_size=6)
    exact = [c for c in page.items if c.name.casefold() == name.casefold()]
    hits = exact if len(exact) == 1 else page.items
    if not hits:
        raise ToolError(f"No company matches {name!r}. Try search_companies with a shorter name.")
    if len(hits) > 1:
        some = "; ".join(f"{c.name} (company_id {c.id})" for c in hits[:5])
        raise ToolError(f"{page.total} companies match {name!r}: {some}. Call again with company_id.")
    return hits[0].id


def _latest(values: list[datetime | None]) -> str | None:
    known = [ensure_utc(v) for v in values if v is not None]
    return _iso(max(known)) if known else None


def company_details(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    limit = _limit(args)
    private = _flag(args, "include_contact_details")
    company_id = _find_company(db, args)
    try:
        co = companies.get_company(db, company_id)
        life = lifecycle.life_view(db, company_id)
        roles = lifecycle.person_roles(db, company_id)
    except DomainError as exc:
        if exc.http_status != 404:
            raise
        raise ToolError(f"No company with company_id {company_id}. Use search_companies to find it.") from None

    def text(value: str | None, n: int = DETAIL_MAX) -> str | None:
        return _clip(value, n, raw=private)

    people = []
    for c in co.contacts[:PEOPLE_MAX]:
        person: dict[str, Any] = {"id": c.id, "name": c.full_name, "title": c.title, "role": roles.get(c.id)}
        if private:
            person.update(email=c.email, phone=c.phone, linkedin_url=c.linkedin_url)
        people.append(_linked(person, f"/contacts/{c.id}"))

    open_fus: list[Any] = []
    for p in [p for p in co.prospects if p.status == "open"][:SUB_LIST_MAX]:
        open_fus += [f for f in followups.for_prospect(db, p.id, done_limit=0) if not f.done]
    if life.open_lead_id:
        open_fus += [f for f in followups.for_lead(db, life.open_lead_id) if not f.done]
    open_fus.sort(key=lambda f: (f.due_on, f.id))

    def event(item: Any) -> dict[str, Any]:
        # a reply event never carries text: its note can quote the reply
        body = None if item.kind == "reply_received" else text(item.body)
        return _linked({"at": _iso(item.occurred_at), "kind": item.kind, "label": item.kind_label, "by": item.actor, "text": body},
                       item.href)

    history = []
    for item in [i for i in co.timeline if i.kind in STAGE_HISTORY_KINDS][:HISTORY_MAX]:
        data = item.data or {}
        row = event(item)
        row.pop("url", None)
        for key in ("from", "to"):
            if isinstance(data.get(key), str):
                row[key] = data[key]
        history.append(row)

    primary = next((p for p in co.prospects if p.id == life.primary_prospect_id), None)
    last = co.timeline[0] if co.timeline else None
    states = Counter(m.state for m in co.messages)
    lead = next((ld for ld in co.leads if ld.id == life.open_lead_id), None)
    return _linked({
        "id": co.id, "name": co.name, "website": co.website, "city": co.city, "linkedin_page": co.linkedin_url,
        "stage": co.stage, "stage_label": life.stage_label, "status": co.sub_status, "status_label": life.sub_label,
        "closed_as": life.off_ramp_label, "closed_reason": text(life.off_ramp_reason, TEXT_MAX),
        "owner": life.owner_name, "priority": primary.priority if primary else None,
        "tags": [t.name for t in co.characteristics][:SUB_LIST_MAX], "customer_since": life.client_since.isoformat() if life.client_since else None,
        "notes": text(co.notes),
        "people_total": len(co.contacts), "people": people, "contact_details_included": private,
        "open_lead": {
            "id": lead.id, "stage": lead.stage, "stage_label": lead.stage_label, "opened_at": _iso(lead.opened_at),
            "meeting_at": _iso(lead.meeting_at), "proposal_sent_on": lead.proposal_sent_on.isoformat() if lead.proposal_sent_on else None,
            "value_estimate": lead.value_estimate, "outcome_note": text(lead.outcome_note, TEXT_MAX),
        } if lead else None,
        "last_touch": {
            "last_activity_at": _iso(last.occurred_at) if last else None,
            "last_activity": last.kind_label if last else None,
            "days_since_last_activity": max((utcnow() - ensure_utc(last.occurred_at)).days, 0) if last else None,
            "last_contacted_at": _latest([p.contacted_at for p in co.prospects]),
            "last_response_at": _latest([p.responded_at for p in co.prospects]),
            "last_email_sent_at": _latest([m.sent_at for m in co.messages]),
        },
        "next_follow_up": _follow_up(open_fus[0]) if open_fus else None,
        "open_follow_ups_total": len(open_fus),
        "open_follow_ups": [_follow_up(f) for f in open_fus[:SUB_LIST_MAX]],
        "stage_history": history,
        "recent_activity": [event(i) for i in co.timeline[:limit]],
        "emails": {
            "total": len(co.messages), "by_state": dict(states), "replied": sum(1 for m in co.messages if m.reply_status == "replied"),
            "recent": [
                _linked({"id": m.id, "subject": _clip(m.subject), "state": m.state, "sent_at": _iso(m.sent_at),
                         "reply_status": m.reply_status, "sender": m.owner_name}, f"/outreach/messages/{m.id}")
                for m in co.messages[:SUB_LIST_MAX]
            ],
        },
        "enquiries_total": len(co.enquiries),
        "enquiries": [
            _linked({"id": e.id, "summary": _clip(e.requirement_summary), "priority": e.priority, "status": e.deal_label,
                     "added_on": e.date_added.date().isoformat() if e.date_added else None}, f"/enquiries/{e.id}")
            for e in co.enquiries[:SUB_LIST_MAX]
        ],
    }, _company_path(co.id))


def outreach_status(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    limit = _limit(args)
    private = _flag(args, "include_contact_details")
    since, until = _range(args)
    buckets = overview.status_overview(db, member_id=_owner(db, args), since=since, until=until, limit=limit)

    def row(m: overview.OutboxRow) -> dict[str, Any]:
        out: dict[str, Any] = {
            "id": m.id, "state": m.state, "subject": _clip(m.subject), "sender": m.owner_name, "company": m.company_name,
            "company_id": m.company_id, "created_at": _iso(m.created_at), "sent_at": _iso(m.sent_at),
            "reply_status": m.reply_status, "last_reply_at": _iso(m.last_reply_at), "is_follow_up": m.is_follow_up,
        }
        if private:
            out["to"] = _clip(m.to_addrs, raw=True)
        if url := _url(_company_path(m.company_id)):
            out["company_url"] = url
        return _linked(out, f"/outreach/messages/{m.id}")

    result: dict[str, Any] = {name: {"total": b.total, "shown": len(b.items), "truncated": b.total > len(b.items),
                                     "emails": [row(m) for m in b.items]}
                              for name, b in buckets.items()}
    result["truncated"] = any(b.total > len(b.items) for b in buckets.values())  # the buckets overlap: no grand total
    result["contact_details_included"] = private
    return _linked(result, "/outreach")


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    run: Callable[..., dict[str, Any]]  # read: (db, args); write: (db, args, member)
    write: bool = False  # a write tool: no readOnlyHint (Zer0 asks the person to confirm), editor+ and a team member


_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": DEFAULT_LIMIT, "description": "Max rows (default 20, max 50)."}
_Q = {"type": "string", "description": "Optional name search."}
_OWNER = {"type": "string", "description": "Optional: only the companies owned by this team member (their name, e.g. 'Priya')."}
_PRIORITY = {"type": "string", "enum": list(PRIORITIES), "description": "Optional: only this priority ('none' = no priority set)."}
_CONTACT_DETAILS = {
    "type": "boolean", "default": False,
    "description": "PERSONAL DATA. true also returns people's e-mail addresses, phone numbers and personal LinkedIn links, and "
                   "stops masking them in notes. Leave false unless the asker explicitly needs to contact someone.",
}
_LINKS = " Results include `url` links into the sales0 web app: show them so people can open the record."


def _from(what: str) -> dict[str, Any]:
    return {"type": "string", "description": f"Optional, ISO 8601 date (YYYY-MM-DD) or date-time, inclusive: {what} on or after it."}


def _to(what: str) -> dict[str, Any]:
    return {"type": "string", "description": f"Optional, ISO 8601 date (YYYY-MM-DD) or date-time, EXCLUSIVE: {what} before it "
                                              "(for 'up to and including 31 Jan' pass the 1 Feb date)."}


TOOLS: list[Tool] = [
    Tool(
        "pipeline_summary",
        "sales0 (the sales/marketing agent: LinkedIn enquiries, CRM, outreach e-mail). Use for 'how is the sales pipeline "
        "doing': counts of prospects per stage, open leads per stage, recently won/lost, active clients, and how many "
        "follow-ups are due or overdue. Read-only counts, no personal data; start here when you need the stage names. "
        "For docs/knowledge questions use the docs agent instead." + _LINKS,
        {"type": "object", "properties": {}, "additionalProperties": False},
        pipeline_summary,
    ),
    Tool(
        "list_pipeline",
        "sales0 CRM board: list prospects (people who showed interest/were contacted) or leads (open sales opportunities) "
        "grouped by stage, highest priority first. Use to answer 'which leads are open', 'who is in proposal stage', "
        "'what high-priority prospects does Priya have', 'which prospects came in this month'. Returns per card: name, "
        "company, priority, source, dates, next follow-up, flags; each column has the true `total`. Never message bodies "
        "or contact details. For one company in depth use company_details." + _LINKS,
        {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["prospects", "leads"], "default": "prospects"},
            "stage": {"type": "string", "description": "Optional: only this stage (use pipeline_summary to see stage names)."},
            "q": _Q, "priority": _PRIORITY, "owner": _OWNER,
            "source": {"type": "string", "enum": list(PROSPECT_SOURCES), "description": "Optional: how the prospect came in."},
            "from": _from("prospects added / leads opened"), "to": _to("prospects added / leads opened"),
            "limit": _LIMIT}, "additionalProperties": False},
        list_pipeline,
    ),
    Tool(
        "due_follow_ups",
        "sales0: sales follow-ups that are overdue or due today (who to chase, the company, what kind, due date, planned "
        "channel, who it is assigned to, short note, and whether an e-mail draft is waiting). Use for 'what follow-ups are "
        "due' / 'who should we chase' / 'what does Priya need to follow up on'. Only follow-ups already due (today or "
        "earlier), not future ones. Read-only; does not send anything and never shows e-mail text." + _LINKS,
        {"type": "object", "properties": {
            "owner": {"type": "string", "description": "Optional: a team member's name; keeps the follow-ups assigned to them or to nobody yet."},
            "from": _from("follow-ups due"), "to": _to("follow-ups due"),
            "limit": _LIMIT}, "additionalProperties": False},
        due_follow_ups,
    ),
    Tool(
        "search_companies",
        "sales0 CRM: find companies the sales team knows about (by name or website) with their pipeline stage, status, "
        "priority and counts of prospects, clients, contacts, enquiries and open follow-ups. Use for 'do we know company "
        "X', 'which companies are leads', 'what companies did we add last week', and to get the company_id that "
        "company_details needs. No notes, e-mails or contact details." + _LINKS,
        {"type": "object", "properties": {
            "q": _Q,
            "stage": {"type": "string", "enum": list(COMPANY_STAGES), "description": "Optional: only companies at this stage (client = customer)."},
            "priority": _PRIORITY, "owner": _OWNER,
            "from": _from("companies added"), "to": _to("companies added"),
            "limit": _LIMIT}, "additionalProperties": False},
        search_companies,
    ),
    Tool(
        "company_details",
        "sales0 CRM: everything needed to act on ONE company. Use for 'what is our status with X', 'who do we talk to at "
        "X', 'when did we last contact X', 'what is the next step with X'. Give company_id (from search_companies or any "
        "other result) or the company name. Returns stage, status, owner, priority, team notes, the people there (names, "
        "titles, roles), the open lead, last touch (last activity / contact / response / e-mail sent), the next and open "
        "follow-ups, stage history, recent activity, outreach e-mail metadata (subject, state, reply status; never the "
        "e-mail text) and enquiries. People's e-mail addresses and phone numbers are personal data and are returned only "
        "with include_contact_details=true." + _LINKS,
        {"type": "object", "properties": {
            "company_id": {"type": "integer", "minimum": 1, "description": "The company's id (preferred)."},
            "name": {"type": "string", "description": "The company name, if you have no id. Several matches are returned as an error listing the ids."},
            "include_contact_details": _CONTACT_DETAILS,
            "limit": {**_LIMIT, "description": "Max recent-activity rows (default 20, max 50)."}}, "additionalProperties": False},
        company_details,
    ),
    Tool(
        "outreach_status",
        "sales0 outreach e-mail status across the team: how many e-mails are waiting (drafts not sent yet), sent, replied "
        "to, or failed, with a newest-first list of each. Use for 'what drafts are waiting', 'what did we send this "
        "week', 'who replied', 'what is in Priya's outbox'. Metadata only: subject, state, sender, company, dates and "
        "reply status; NEVER the e-mail body or the reply text. Recipient addresses are personal data and are returned "
        "only with include_contact_details=true. Read-only: it cannot approve or send." + _LINKS,
        {"type": "object", "properties": {
            "owner": {"type": "string", "description": "Optional: only this team member's e-mails (their name)."},
            "from": _from("drafts created / e-mails sent / replies received"),
            "to": _to("drafts created / e-mails sent / replies received"),
            "include_contact_details": _CONTACT_DETAILS,
            "limit": _LIMIT}, "additionalProperties": False},
        outreach_status,
    ),
]
BY_NAME = {t.name: t for t in TOOLS}
