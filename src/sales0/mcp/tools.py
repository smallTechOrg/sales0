"""The read-only MCP tools. Each one wraps an EXISTING service query and returns a small, bounded, plain dict.

Privacy decisions (sales0 sends from each person's own Gmail): no email/message bodies, no OAuth data, no tokens,
no contact e-mail addresses or phone numbers, no LinkedIn post text. Only CRM/pipeline summaries and bounded lists of
business names, stages and dates. No ``audience`` / ``conversation`` / ``asker_slack_id`` argument is declared, so
Zer0 injects nothing: the answers are the same for every asker and contain nothing person-private.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from sqlalchemy.orm import Session

from sales0.db.models.enums_crm import LEAD_STAGES, PROSPECT_STAGES
from sales0.services.crm import companies, followups, pipeline

DEFAULT_LIMIT = 20
MAX_LIMIT = 50
TEXT_MAX = 200


class ToolError(Exception):
    """Bad arguments: becomes an ``isError: true`` tool result."""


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
    return value.strip()[:100]


def _clip(text: str | None, n: int = TEXT_MAX) -> str | None:
    if not text:
        return None
    text = " ".join(text.split())
    return text if len(text) <= n else text[: n - 1] + "…"


def pipeline_summary(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    s = pipeline.summary(db)
    return {
        "prospects_by_stage": s.prospects_by_stage,
        "open_leads_by_stage": s.leads_by_stage,
        "closed_last_90_days": s.closed_recent,
        "clients_active": s.clients_active,
        "clients_legacy": s.clients_legacy,
        "follow_ups_due_today": s.due_today,
        "follow_ups_overdue": s.overdue,
    }


def list_pipeline(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    kind = args.get("kind", "prospects")
    if kind not in ("prospects", "leads"):
        raise ToolError("kind must be 'prospects' or 'leads'")
    stage = _opt_str(args, "stage")
    valid = PROSPECT_STAGES if kind == "prospects" else LEAD_STAGES
    if stage is not None and stage not in valid:
        raise ToolError(f"stage must be one of: {', '.join(valid)}")
    limit = _limit(args)
    board = pipeline.board(db, kind=kind, q=_opt_str(args, "q"), per_column=limit)
    columns = []
    for col in board.columns:
        if stage is not None and col.stage != stage:
            continue
        cards = []
        for c in col.cards[:limit]:
            if kind == "prospects":
                cards.append({
                    "id": c.id, "name": c.name, "company": c.company_name, "priority": c.priority,
                    "contacted_at": c.contacted_at.date().isoformat() if c.contacted_at else None,
                    "responded": c.responded_at is not None,
                    "next_follow_up_on": c.next_follow_up_on.isoformat() if c.next_follow_up_on else None,
                    "flags": [f.kind for f in c.flags],
                })
            else:
                cards.append({
                    "id": c.id, "prospect": c.prospect_name, "company": c.company_name, "priority": c.priority,
                    "opened_at": c.opened_at.date().isoformat(),
                    "meeting_at": c.meeting_at.isoformat() if c.meeting_at else None,
                    "value_estimate": c.value_estimate, "days_since_activity": c.days_since_activity,
                    "outcome_note": _clip(c.outcome_note), "flags": [f.kind for f in c.flags],
                })
        columns.append({"stage": col.stage, "label": col.label, "total": col.total, "shown": len(cards), "cards": cards})
    return {"kind": kind, "columns": columns}


def due_follow_ups(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    limit = _limit(args)
    panel = followups.list_due(db)

    def row(f: Any) -> dict[str, Any]:
        return {
            "prospect_id": f.prospect_id, "lead_id": f.lead_id, "who": f.who, "kind": f.kind_label,
            "due_on": f.due_on.isoformat(), "planned_channel": f.planned_channel, "note": _clip(f.note),
        }

    return {
        "overdue_total": len(panel.overdue), "due_today_total": len(panel.due_today),
        "overdue": [row(f) for f in panel.overdue[:limit]],
        "due_today": [row(f) for f in panel.due_today[:limit]],
    }


def search_companies(db: Session, args: dict[str, Any]) -> dict[str, Any]:
    limit = _limit(args)
    page = companies.list_companies(db, q=_opt_str(args, "q"), page_size=limit)
    return {
        "total": page.total,
        "companies": [
            {
                "id": c.id, "name": c.name, "website": c.website, "city": c.city, "stage": c.stage, "priority": c.priority,
                "prospects": c.prospects, "clients": c.clients, "contacts": c.contacts, "enquiries": c.enquiries,
                "open_follow_ups": c.open_follow_ups,
            }
            for c in page.items
        ],
    }


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    input_schema: dict[str, Any]
    run: Callable[[Session, dict[str, Any]], dict[str, Any]]


_LIMIT = {"type": "integer", "minimum": 1, "maximum": MAX_LIMIT, "default": DEFAULT_LIMIT, "description": "Max rows (default 20, max 50)."}
_Q = {"type": "string", "description": "Optional name search."}

TOOLS: list[Tool] = [
    Tool(
        "pipeline_summary",
        "sales0 (the sales/marketing agent: LinkedIn enquiries, CRM, outreach e-mail). Use for 'how is the sales pipeline "
        "doing': counts of prospects per stage, open leads per stage, recently won/lost, active clients, and how many "
        "follow-ups are due or overdue. Read-only counts, no personal data. For docs/knowledge questions use the docs agent instead.",
        {"type": "object", "properties": {}, "additionalProperties": False},
        pipeline_summary,
    ),
    Tool(
        "list_pipeline",
        "sales0 CRM board: list prospects (people who showed interest/were contacted) or leads (open sales opportunities) "
        "grouped by stage, highest priority first. Use to answer 'which leads are open', 'who is in proposal stage', "
        "'what prospects do we have'. Names, companies, stage, priority, dates only; never message bodies or contact details.",
        {"type": "object", "properties": {
            "kind": {"type": "string", "enum": ["prospects", "leads"], "default": "prospects"},
            "stage": {"type": "string", "description": "Optional: only this stage (use pipeline_summary to see stage names)."},
            "q": _Q, "limit": _LIMIT}, "additionalProperties": False},
        list_pipeline,
    ),
    Tool(
        "due_follow_ups",
        "sales0: sales follow-ups that are overdue or due today (who to chase, what kind, due date, short note). Use for "
        "'what follow-ups are due' / 'who should we chase'. Read-only; does not send anything and never shows e-mail text.",
        {"type": "object", "properties": {"limit": _LIMIT}, "additionalProperties": False},
        due_follow_ups,
    ),
    Tool(
        "search_companies",
        "sales0 CRM: find companies the sales team knows about (by name) with their pipeline stage, priority and counts of "
        "prospects, clients, contacts, enquiries and open follow-ups. Use for 'do we know company X' / 'what is our status with X'. "
        "No notes, e-mails or contact details.",
        {"type": "object", "properties": {"q": _Q, "limit": _LIMIT}, "additionalProperties": False},
        search_companies,
    ),
]
BY_NAME = {t.name: t for t in TOOLS}
