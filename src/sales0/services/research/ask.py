"""SMA-280: Ask AI on the company page. ONE call over the company's whole history (every prospect's records, all our
notes in full, the follow-up log, meetings with notes and transcripts, the company timeline); the answer is shown, not
stored. Logged in ``llm_calls`` as the ``summary`` feature (prompt version ``ask-v1``) so it counts in costs and the
spend cap without a new feature value."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.agent.research.loop import FATAL_LLM_ERRORS, PROMPTS_DIR, _env
from sales0.db.models import Company, LlmCall, ProspectNote, TimelineEvent
from sales0.db.models.engage import FollowUpNote
from sales0.db.models.meetings import Meeting
from sales0.errors import DomainError
from sales0.llm import LLMBadResponse, LLMClient, LLMError, get_llm_client
from sales0.llm.client import StructuredRequest
from sales0.llm.provider import active_model
from sales0.services._common import now_or
from sales0.services.costs_report import ensure_within_spend_cap
from sales0.services.research import context

PROMPT_VERSION = "ask-v1"
TOOL_NAME = "record_answer"
MAX_QUESTION = 1000
MAX_RECORDS = 90_000  # thorough: the whole history fits for nearly every company
NOTE_CHARS, MEETING_CHARS, TRANSCRIPT_CHARS = 4000, 4000, 12_000


class Answer(BaseModel):
    answer: str = Field(min_length=1, max_length=12_000)
    sources: list[str] = Field(default_factory=list, max_length=8)

    @field_validator("sources", mode="before")
    @classmethod
    def _src(cls, v: Any) -> Any:
        return [" ".join(str(x).split())[:120] for x in v if str(x).strip()][:8] if isinstance(v, list) else []


def tool_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "answer": {"type": "string", "description": "the answer, plain text: direct answer first, then the supporting detail with dates"},
            "sources": {"type": "array", "items": {"type": "string"}, "description": "the dated records relied on most, a few words each; at most 8"},
        },
        "required": ["answer", "sources"],
    }


@dataclass
class AskResult:
    status: str  # done | failed
    question: str
    answer: str = ""
    sources: list[str] = field(default_factory=list)
    error: str | None = None
    records_chars: int = 0
    cost_usd_micros: int = 0


def _day(d: Any) -> str:
    return f"{d:%d %b %Y}" if d else "undated"


def records(db: Session, company_id: int) -> str:
    """Everything we know about the company, as text: each prospect's full records block, then our notes, the
    follow-up log, meetings and the company timeline in full (not cut short like the summary's)."""
    from sales0.services.crm import lifecycle

    co = db.get(Company, company_id)
    if co is None:
        raise DomainError("company_not_found", "No such company.", 404)
    life = lifecycle.life_view(db, company_id)
    out: list[str] = [f"Company: {co.name} | stage {life.stage_label}" + (f" · {life.sub_label}" if life.sub_label else "")
                      + (f" | closed: {life.off_ramp_label}" if life.off_ramp else "")]
    ps = lifecycle.ledger_prospects(db, company_id)
    primary = life.primary_prospect_id
    for p in sorted(ps, key=lambda x: (x.id != primary, -x.id)):
        out += ["", f"=== Prospect record #{p.id}" + (" (current)" if p.id == primary else "") + " ===",
                context.build(db, p.id, detail="summary")]
    pids = [p.id for p in ps]
    notes = list(db.scalars(select(ProspectNote).where(ProspectNote.prospect_id.in_(pids)).order_by(ProspectNote.created_at))) if pids else []
    if notes:
        out += ["", "=== All our notes (oldest first, in full) ==="]
        out += [f"- {_day(n.created_at)} {n.author}: {context._block(n.body, NOTE_CHARS)}" for n in notes]  # noqa: SLF001
    logs = list(db.scalars(select(FollowUpNote).where(
        (FollowUpNote.company_id == company_id) | FollowUpNote.prospect_id.in_(pids or [-1])).order_by(FollowUpNote.happened_on, FollowUpNote.id)))
    if logs:
        out += ["", "=== Follow-up log: what happened on each touch (oldest first) ==="]
        for f in logs:
            who = f" with {f.contact_name}" if f.contact_name else ""
            out.append(f"- {_day(f.happened_on)} {f.how}{who} ({f.actor}): {context._block(f.notes or f.raw_text, NOTE_CHARS)}")  # noqa: SLF001
    meetings = list(db.scalars(select(Meeting).where(Meeting.company_id == company_id).order_by(Meeting.held_at)))
    if meetings:
        out += ["", "=== Meetings (oldest first) ==="]
        for m in meetings:
            out.append(f"- {_day(m.held_at)} {m.title} ({m.kind}, {m.actor})")
            if m.notes:
                out.append("  Notes: " + context._block(m.notes, MEETING_CHARS))  # noqa: SLF001
            if m.transcript:
                out.append("  Transcript: " + context._block(m.transcript, TRANSCRIPT_CHARS))  # noqa: SLF001
    events = list(db.scalars(select(TimelineEvent).where(TimelineEvent.company_id == company_id, TimelineEvent.kind != "sheet_updated")
                             .order_by(TimelineEvent.occurred_at.desc()).limit(80)))
    if events:
        out += ["", "=== Company timeline (newest first) ==="]
        out += [f"- {_day(t.occurred_at)} {t.kind.replace('_', ' ')}" + (f": {context._one_line(t.body, 300)}" if t.body else "")  # noqa: SLF001
                + f" ({t.actor})" for t in events]
    text = "\n".join(out).strip()
    return text if len(text) <= MAX_RECORDS else text[: MAX_RECORDS - 40].rstrip() + "\n[... older records cut for length]"


def _log(resp: Any, exc: Exception | None, now: datetime) -> LlmCall:
    if exc is not None:
        return LlmCall(feature="summary", model=active_model(), prompt_version=PROMPT_VERSION, status="error",
                       error_type=str(getattr(exc, "error_type", type(exc).__name__))[:100], created_at=now)
    return LlmCall(feature="summary", model=resp.model[:100], prompt_version=PROMPT_VERSION, input_tokens=resp.input_tokens,
                   output_tokens=resp.output_tokens, cost_usd_micros=resp.cost_usd_micros, latency_ms=resp.latency_ms, status="ok",
                   request_id=resp.request_id[:100] if resp.request_id else None, created_at=now)


def ask(db: Session, llm: LLMClient | None, company_id: int, question: str, *, asker: str = "the team",
        now: datetime | None = None) -> AskResult:
    """One request. Flushes the ``llm_calls`` row; the caller commits. ``LLMAuthError`` / ``LLMModelNotFound`` propagate."""
    q = " ".join((question or "").split())
    if not q:
        raise DomainError("question_invalid", "Type a question first.", 400)
    if len(q) > MAX_QUESTION:
        raise DomainError("question_invalid", f"The question is at most {MAX_QUESTION} characters.", 400)
    stamp = now_or(now)
    ensure_within_spend_cap(db, stamp)
    co = db.get(Company, company_id)
    if co is None:
        raise DomainError("company_not_found", "No such company.", 404)
    recs = records(db, company_id)
    user = _env().get_template("ask_company_user.md.j2").render(name=co.name, records=recs, asker=asker, question=q)
    req = StructuredRequest(
        feature="summary",
        system=(PROMPTS_DIR / "ask_company_system.md").read_text(encoding="utf-8").strip() + "\n",
        messages=[{"role": "user", "content": user.strip() + "\n"}],
        tool_name=TOOL_NAME,
        tool_description="Record the answer to the team's question about this company.",
        input_schema=tool_schema(),
        max_tokens=3000,
        prompt_version=PROMPT_VERSION,
        log_context={"input_summary": f"ask {co.name[:60]}"},
    )
    client = llm or get_llm_client()
    called = datetime.now(UTC)
    try:
        resp = client.structured(req)
    except FATAL_LLM_ERRORS as exc:
        db.add(_log(None, exc, called))
        db.flush()
        raise
    except (LLMBadResponse, LLMError) as exc:
        db.add(_log(None, exc, called))
        db.flush()
        return AskResult(status="failed", question=q, error="The AI service is unavailable right now. Try again in a minute.",
                         records_chars=len(recs))
    db.add(_log(resp, None, called))
    db.flush()
    try:
        if resp.tool_input is None:
            raise ValueError("no record_answer call")
        a = Answer.model_validate(resp.tool_input)
    except (ValidationError, ValueError):
        return AskResult(status="failed", question=q, error="The AI did not return a usable answer. Try again.",
                         records_chars=len(recs), cost_usd_micros=resp.cost_usd_micros)
    return AskResult(status="done", question=q, answer=a.answer.strip(), sources=a.sources, records_chars=len(recs),
                     cost_usd_micros=resp.cost_usd_micros)


__all__ = ["Answer", "AskResult", "ask", "records"]
