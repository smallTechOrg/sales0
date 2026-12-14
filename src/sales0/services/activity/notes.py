"""SMA-69: read every follow-up, note and form note into structured activity events, in the background.

Sources (the text is never edited):

* ``follow_up_note`` - the free-text follow-up log (``follow_up_notes.raw_text``; its How is already structured)
* ``prospect_note``  - "Our notes" on a company (``prospect_notes.body``)
* ``follow_up``      - a done follow-up (it IS an outbound follow-up; its note may say more)
* ``form_note``      - the note typed into a form: a stage move, a lead stage, a logged call / meeting (timeline)

Each note is read once (``note_readings``; read again when its text changes). The AI reads a batch of notes in one
call; when the AI is not set up, out of budget or failing, the rules read them instead (lower confidence) and the AI
reads them again on a later nightly pass. Events below ``MIN_CONFIDENCE`` are stored but stay out of headline counts.
"""

from __future__ import annotations

import hashlib
import re
import threading
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sales0.config import get_settings
from sales0.db.models import ActivityEvent, FollowUp, FollowUpNote, LlmCall, NoteReading, Prospect, ProspectNote, TimelineEvent
from sales0.db.models.analytics import ACTIVITY_CHANNELS, ACTIVITY_DIRECTIONS, ACTIVITY_TYPES, MIN_CONFIDENCE
from sales0.logging import get_logger

log = get_logger("sales0.activity.notes")

PROMPT_VERSION = "activity-notes-v2"
UNSURE_REPLY = 0.45  # SMA-223: a reply the note does not clearly report waits for a person (below MIN_CONFIDENCE)
RECHECK_KEY = "activity_notes.reply_recheck_v2"
TOOL_NAME = "record_activity"
PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"
AI_BATCH = 12
MAX_TEXT = 1500
FORM_KINDS = ("stage_change", "lead_created", "lead_stage", "call", "meeting")


@dataclass
class Note:
    source: str
    source_id: int
    text: str
    on: date
    prospect_id: int | None = None
    company_id: int | None = None
    contact_id: int | None = None
    contact_name: str | None = None
    how: str | None = None  # a channel already known (the follow-up log's How, a follow-up's channel)
    known: list[dict[str, Any]] = field(default_factory=list)  # events that are certain from the record itself

    @property
    def digest(self) -> str:
        return hashlib.sha1(f"{self.on.isoformat()}|{self.how or ''}|{self.text}".encode()).hexdigest()[:16]


# ------------------------------------------------------------------------------------------------ gathering notes
def _local_date(at: datetime | None) -> date:
    at = at or datetime.now(UTC)
    return (at if at.tzinfo else at.replace(tzinfo=UTC)).astimezone(get_settings().tz).date()


def _channel(how: str | None) -> str | None:
    h = (how or "").lower()
    if h.startswith("linkedin"):
        return "linkedin"
    return h if h in ACTIVITY_CHANNELS else None


def gather(db: Session) -> Iterable[Note]:
    for n in db.scalars(select(FollowUpNote).order_by(FollowUpNote.id)):
        if n.how == "review":  # SMA-203: a reviewer's notes are not something that happened with the company
            continue
        media = [m for m in (n.mediums or "").split(",") if m] or [n.how]
        # SMA-203: an entry over several mediums is an outbound touch on each (analytics count every one, "Other" too)
        known = [{"channel": _channel(m) or "other", "direction": "outbound", "event_type": "follow_up", "confidence": 0.9}
                 for m in media] if len(media) > 1 else []
        yield Note("follow_up_note", n.id, n.raw_text or n.notes or "", n.happened_on, n.prospect_id, n.company_id, n.contact_id,
                   n.contact_name, _channel(media[0]), known=known)
    for n in db.scalars(select(ProspectNote).order_by(ProspectNote.id)):
        yield Note("prospect_note", n.id, n.body or "", _local_date(n.created_at), n.prospect_id)
    for f in db.scalars(select(FollowUp).where(FollowUp.done_at.is_not(None)).order_by(FollowUp.id)):
        ch = _channel(f.channel) or "other"
        yield Note("follow_up", f.id, f.note or "", _local_date(f.done_at), f.prospect_id, None, getattr(f, "contact_id", None),
                   None, ch, known=[{"channel": ch, "direction": "outbound", "event_type": "follow_up", "confidence": 1.0}])
    for te in db.scalars(select(TimelineEvent).where(TimelineEvent.kind.in_(FORM_KINDS)).order_by(TimelineEvent.id)):
        d = te.data or {}
        if d.get("system"):
            continue
        text = d.get("note") or d.get("outcome_note") or (te.body if te.kind in ("call", "meeting") else None)
        if not text or not str(text).strip():
            continue
        how = "call" if te.kind == "call" else ("meeting" if te.kind == "meeting" else _channel(d.get("channel")))
        yield Note("form_note", te.id, str(text), _local_date(te.occurred_at), te.prospect_id, te.company_id, te.contact_id, None, how)


# ------------------------------------------------------------------------------------------------ the rules reader
_CHANNEL_WORDS: tuple[tuple[str, str], ...] = (
    ("whatsapp", r"\bwhats ?app\b|\bwa\b"), ("linkedin", r"linked ?in|\binmail\b|connect(ion)? request|\bconnected\b"),
    ("email", r"\be-?mail(ed)?\b|\bmail(ed)?\b"), ("meeting", r"\bmeeting\b|\bmet\b|\bzoom\b|\bteams\b|\bg-?meet\b|\bdemo\b"),
    ("call", r"\bcall(ed|ing)?\b|\bphone(d)?\b|\bspoke\b|\bspoken\b|\brang\b"), ("text", r"\btext(ed)?\b|\bsms\b"),
)
_TYPE_RULES: tuple[tuple[str, str, str, float], ...] = (  # (event type, direction, pattern, confidence)
    ("no_response", "outbound", r"no (response|reply|answer)|not respond|didn'?t (respond|reply)|did not (respond|reply)|unanswered|ghost", 0.75),
    ("rejection", "inbound", r"not interested|declined|no requirement|no need|rejected|went with|chose (another|a competitor)", 0.75),
    ("pricing_asked", "inbound", r"pric(e|ing)|quote|quotation|commercials|rate card|\bcost(s|ing)?\b|budget", 0.7),
    ("custom_profile_asked", "inbound", r"custom (trainer )?profile|trainer profile|\bprofiles?\b.*(share|send|asked)|\bcv\b|resume", 0.65),
    ("proposal_sent", "outbound", r"(sent|shared|submitted) (the |a |our )?proposal|proposal (sent|shared|submitted)", 0.75),
    ("meeting_held", "inbound", r"had (a |the )?(call|meeting|discussion)|spoke (to|with)|meeting (done|held|went)|demo (done|given)|\bmet\b", 0.65),
    ("interest", "inbound", r"(?<!not )interested|keen|wants? (to|a|the)|asked for|looking for|requirement", 0.6),
    ("reply", "inbound", r"replied|responded|got back|wrote back|reply received|response received", 0.65),
    ("first_outreach", "outbound", r"connect(ion)? request|first (message|mail|email|contact)|intro(duction|duced)?\b|reached out|cold", 0.6),
    ("follow_up", "outbound", r"follow(ed)?[ -]?up|reminded|ping(ed)?|nudge|chased|sent|messaged|called|emailed", 0.6),
)


def read_by_rules(note: Note) -> list[dict[str, Any]]:
    low = re.sub(r"\s+", " ", note.text.lower())
    channel = note.how
    if channel is None:
        for name, pat in _CHANNEL_WORDS:
            if re.search(pat, low):
                channel = name
                break
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for etype, direction, pat, conf in _TYPE_RULES:
        if etype in seen or not re.search(pat, low):
            continue
        if etype in ("interest", "reply") and "rejection" in seen:
            continue
        if etype == "reply":  # SMA-223: "not responded", "check if they responded" are not replies
            if "no_response" in seen:
                continue
            clear = reply_clarity(low)
            if clear is None:
                continue
            if not clear:
                conf = UNSURE_REPLY
        if etype == "follow_up" and (seen & {"first_outreach", "proposal_sent"}):
            continue
        seen.add(etype)
        out.append({"channel": channel or "other", "direction": direction, "event_type": etype, "confidence": conf})
    return out


_REPLY = re.compile(r"\b(replied|responded|got back|wrote back|reply received|response received)\b")
_NOT_A_REPLY = re.compile(  # the few words before say it did not happen: a negation, a reminder, a check, a wait
    r"(\b(not|no|never|yet to|if|whether|check|checking|see|remind|reminder|wait|waiting|await|awaiting|expect|expecting|hope|"
    r"hoping|until|unless|ask|asking|follow up)\b|n'?t\b)\W+(\w+\W+){0,3}$")
_MAYBE_A_REPLY = re.compile(r"\b(when|once|might|may|maybe|should|probably|perhaps|seems?|think|thought)\b\W+(\w+\W+){0,3}$")


def reply_clarity(low: str) -> bool | None:
    """SMA-223: does the note say the contact actually replied? The whole note is read, not just the word.

    True = clearly; False = unclear (stored below the counting threshold, a person confirms on Metrics);
    None = no: the word only appears in a negation, a reminder, a check or a wait ("not responded",
    "check if they responded", "waiting until they get back")."""
    verdict: bool | None = None
    for m in _REPLY.finditer(low):
        before = low[max(0, m.start() - 40):m.start()]
        if _NOT_A_REPLY.search(before):
            continue
        rest = re.match(r"[^.!?\n]*([.!?\n]|$)", low[m.end():])
        if _MAYBE_A_REPLY.search(before) or (rest is not None and rest.group(1) == "?"):
            verdict = verdict or False
            continue
        return True
    return verdict


# ------------------------------------------------------------------------------------------------ the AI reader
class _Event(BaseModel):
    channel: str = "other"
    direction: str = "outbound"
    event_type: str
    contact: str = Field(default="", max_length=200)
    date: str = ""
    confidence: float = 0.5

    @field_validator("channel", mode="before")
    @classmethod
    def _ch(cls, v: Any) -> Any:
        v = str(v or "").lower()
        return v if v in ACTIVITY_CHANNELS else "other"

    @field_validator("direction", mode="before")
    @classmethod
    def _dir(cls, v: Any) -> Any:
        v = str(v or "").lower()
        return v if v in ACTIVITY_DIRECTIONS else "outbound"

    @field_validator("confidence", mode="before")
    @classmethod
    def _conf(cls, v: Any) -> Any:
        try:
            return min(1.0, max(0.0, float(v)))
        except (TypeError, ValueError):
            return 0.5


class _Read(BaseModel):
    id: int
    events: list[_Event] = Field(default_factory=list)


def tool_schema() -> dict[str, Any]:
    event = {
        "type": "object",
        "properties": {
            "channel": {"type": "string", "enum": list(ACTIVITY_CHANNELS)},
            "direction": {"type": "string", "enum": list(ACTIVITY_DIRECTIONS)},
            "event_type": {"type": "string", "enum": list(ACTIVITY_TYPES)},
            "contact": {"type": "string", "description": "the person named, or ''"},
            "date": {"type": "string", "description": "YYYY-MM-DD it happened when the note says, else ''"},
            "confidence": {"type": "number", "description": "0-1: how sure the note says this happened"},
        },
        "required": ["channel", "direction", "event_type", "contact", "date", "confidence"],
    }
    return {
        "type": "object",
        "properties": {"notes": {"type": "array", "items": {
            "type": "object", "properties": {"id": {"type": "integer"}, "events": {"type": "array", "items": event}},
            "required": ["id", "events"]}}},
        "required": ["notes"],
    }


def _ai_ready(db: Session) -> bool:
    from sales0.llm import provider

    try:
        cfg = provider.current()
    except Exception:  # noqa: BLE001 - no provider row yet
        return False
    if cfg.source != "admin" and not get_settings().api_key_present:
        return False
    from sales0.services.costs_report import SpendCapReached, ensure_within_spend_cap

    try:
        ensure_within_spend_cap(db, datetime.now(UTC))
    except SpendCapReached:
        return False
    return True


def _llm() -> Any:
    """Seam: tests replace this with a fake client (or None for rules only)."""
    from sales0.llm import get_llm_client

    return get_llm_client()


def read_by_ai(db: Session, llm: Any, notes: list[Note]) -> dict[int, list[dict[str, Any]]] | None:
    """{index in ``notes``: events} or None when the AI failed (the caller falls back to the rules)."""
    from sales0.llm import LLMError
    from sales0.llm.client import StructuredRequest
    from sales0.llm.provider import active_model

    body = "\n\n".join(
        f'<note id="{i}" date="{n.on.isoformat()}"' + (f' channel="{n.how}"' if n.how else "") + ">\n"
        + n.text[:MAX_TEXT].replace("<", "&lt;").replace(">", "&gt;") + "\n</note>"
        for i, n in enumerate(notes)
    )
    req = StructuredRequest(
        feature="summary", system=(PROMPTS_DIR / "activity_notes_system.md").read_text(encoding="utf-8").strip() + "\n",
        messages=[{"role": "user", "content": f"Read these {len(notes)} notes.\n\n{body}\n"}], tool_name=TOOL_NAME,
        tool_description="Record what each note says happened.", input_schema=tool_schema(), max_tokens=300 + 220 * len(notes),
        prompt_version=PROMPT_VERSION, log_context={"input_summary": f"{len(notes)} activity notes"},
    )  # fmt: skip
    stamp = datetime.now(UTC)
    try:
        resp = llm.structured(req)
    except LLMError as exc:
        db.add(LlmCall(feature="summary", model=active_model(), prompt_version=PROMPT_VERSION, status="error",
                       error_type=str(getattr(exc, "error_type", type(exc).__name__))[:100], created_at=stamp))
        db.flush()
        return None
    db.add(LlmCall(feature="summary", model=resp.model[:100], prompt_version=PROMPT_VERSION, input_tokens=resp.input_tokens,
                   output_tokens=resp.output_tokens, cost_usd_micros=resp.cost_usd_micros, latency_ms=resp.latency_ms, status="ok",
                   created_at=stamp))
    db.flush()
    out: dict[int, list[dict[str, Any]]] = {}
    for raw in (resp.tool_input or {}).get("notes") or []:
        try:
            r = _Read.model_validate(raw)
        except ValidationError:
            continue
        if 0 <= r.id < len(notes):
            out[r.id] = [e.model_dump() for e in r.events if e.event_type in ACTIVITY_TYPES]
    return out if out or not notes else None


# ------------------------------------------------------------------------------------------------ storing
def _parse_date(text: str, default: date) -> date:
    try:
        d = date.fromisoformat(text[:10])
    except (TypeError, ValueError):
        return default
    return d if abs((d - default).days) <= 60 else default  # a far-off date is a misreading of the note


def _store(db: Session, note: Note, events: list[dict[str, Any]], read_by: str, error: str | None, company_of: dict[int, int | None]) -> int:
    company_id = note.company_id or (company_of.get(note.prospect_id) if note.prospect_id else None)
    reading = db.scalar(select(NoteReading).where(NoteReading.source == note.source, NoteReading.source_id == note.source_id))
    decided: dict[str, float] = {}  # SMA-223: what a person confirmed about this same text stays as they said
    if reading is not None and reading.text_hash == note.digest:
        decided = dict(db.execute(select(ActivityEvent.event_type, ActivityEvent.confidence).where(
            ActivityEvent.source == note.source, ActivityEvent.source_id == note.source_id, ActivityEvent.read_by == "person")).tuples().all())
    if any(e.get("event_type") == "no_response" for e in events):  # "not responded" is never also a reply
        events = [e for e in events if e.get("event_type") != "reply"]
    db.execute(delete(ActivityEvent).where(ActivityEvent.source == note.source, ActivityEvent.source_id == note.source_id))
    seen: set[object] = set()
    n = 0
    for e in [*note.known, *events]:
        etype = e.get("event_type")
        key = (etype, e.get("channel")) if e in note.known else etype  # SMA-203: one known touch per medium
        if etype not in ACTIVITY_TYPES or key in seen or (e not in note.known and any(k == etype or (isinstance(k, tuple) and k[0] == etype) for k in seen)):
            continue
        seen.add(key)
        db.add(ActivityEvent(
            source=note.source, source_id=note.source_id, company_id=company_id, prospect_id=note.prospect_id,
            contact_id=note.contact_id, contact_name=(e.get("contact") or note.contact_name or None),
            channel=e.get("channel") if e.get("channel") in ACTIVITY_CHANNELS else (note.how or "other"),
            direction=e.get("direction") if e.get("direction") in ACTIVITY_DIRECTIONS else "outbound",
            event_type=etype, happened_on=_parse_date(str(e.get("date") or ""), note.on),
            confidence=decided.get(etype, float(e.get("confidence", 0.5))) if e not in note.known else float(e.get("confidence", 0.5)),
            read_by="record" if e in note.known else ("person" if etype in decided else read_by),
        ))
        n += 1
    if reading is None:
        db.add(NoteReading(source=note.source, source_id=note.source_id, text_hash=note.digest, read_by=read_by, events=n, error=error))
    else:
        reading.text_hash, reading.read_by, reading.events, reading.error = note.digest, read_by, n, error
        reading.read_at = datetime.now(UTC)
    return n


@dataclass
class Result:
    read: int = 0
    by_ai: int = 0
    by_rules: int = 0
    events: int = 0
    pending: int = 0


def pending(db: Session, *, retry_rules: bool = False) -> list[Note]:
    done = {(s, i): (h, by, err) for s, i, h, by, err in db.execute(
        select(NoteReading.source, NoteReading.source_id, NoteReading.text_hash, NoteReading.read_by, NoteReading.error))}
    out = []
    for note in gather(db):
        got = done.get((note.source, note.source_id))
        if got is None or got[0] != note.digest or (retry_rules and got[1] == "rules" and got[2]):
            out.append(note)
    return out


def coverage(db: Session) -> tuple[int, int]:
    """(notes read, notes in total)."""
    notes = list(gather(db))
    done = {(s, i, h) for s, i, h in db.execute(select(NoteReading.source, NoteReading.source_id, NoteReading.text_hash))}
    return sum(1 for n in notes if (n.source, n.source_id, n.digest) in done), len(notes)


def read_pending(db: Session, *, llm: Any = "default", limit: int | None = None, retry_rules: bool = False) -> Result:
    """Read the notes not read yet (or changed). ``llm=None`` = rules only. Commits per batch is the caller's job."""
    todo = pending(db, retry_rules=retry_rules)
    res = Result(pending=len(todo))
    if limit is not None:
        todo = todo[:limit]
    if not todo:
        return res
    client = None
    if isinstance(llm, str):
        client = _llm() if _ai_ready(db) else None
    else:
        client = llm
    pids = {n.prospect_id for n in todo if n.prospect_id}
    company_of = {pid: cid for pid, cid in db.execute(select(Prospect.id, Prospect.company_id).where(Prospect.id.in_(pids)))} if pids else {}
    for start in range(0, len(todo), AI_BATCH):
        batch = todo[start:start + AI_BATCH]
        texts = [n for n in batch if n.text.strip()]
        got = read_by_ai(db, client, texts) if client is not None and texts else None
        for note in batch:
            if got is not None and note in texts:
                events, by, err = got.get(texts.index(note), []), "ai", None
                res.by_ai += 1
            else:
                events = read_by_rules(note) if note.text.strip() else []
                by, err = "rules", ("the AI was unavailable" if client is not None else None)
                res.by_rules += 1
            try:
                with db.begin_nested():
                    res.events += _store(db, note, events, by, err, company_of)
                    db.flush()
                res.read += 1
            except IntegrityError:  # another process read it at the same moment
                continue
    log.info("activity_notes_read", read=res.read, by_ai=res.by_ai, by_rules=res.by_rules, events=res.events)
    return res


# ------------------------------------------------------------------------------------------------ SMA-223: replies a person confirms
UNSURE_FLOOR = 0.3


def unsure_replies(db: Session, limit: int = 30) -> list[ActivityEvent]:
    """Replies read from a note that does not make clear the contact answered: not counted until a person confirms."""
    return list(db.scalars(select(ActivityEvent).where(
        ActivityEvent.event_type == "reply", ActivityEvent.read_by.in_(("ai", "rules")),
        ActivityEvent.confidence >= UNSURE_FLOOR, ActivityEvent.confidence < MIN_CONFIDENCE,
    ).order_by(ActivityEvent.happened_on.desc(), ActivityEvent.id.desc()).limit(limit)))


def decide_reply(db: Session, event_id: int, *, replied: bool) -> ActivityEvent | None:
    ev = db.get(ActivityEvent, event_id)
    if ev is None or ev.event_type != "reply" or ev.read_by == "person":
        return None
    ev.confidence, ev.read_by = (1.0 if replied else 0.0), "person"
    db.flush()
    return ev


def recheck_replies(db: Session) -> int:
    """SMA-223, once: every note already read as "they replied" is read again with the stricter reading (the old rules
    counted "not responded" and "check if they responded"). Returns how many notes will be read again."""
    from sales0.db.models import AppMeta

    if db.get(AppMeta, RECHECK_KEY) is not None:
        return 0
    keys = set(db.execute(select(ActivityEvent.source, ActivityEvent.source_id).where(
        ActivityEvent.event_type == "reply", ActivityEvent.read_by.in_(("ai", "rules")))).tuples().all())
    for source, source_id in keys:
        db.execute(delete(NoteReading).where(NoteReading.source == source, NoteReading.source_id == source_id))
    db.add(AppMeta(key=RECHECK_KEY, value=datetime.now(UTC).isoformat()))
    db.flush()
    log.info("activity_notes_reply_recheck", notes=len(keys))
    return len(keys)


# ------------------------------------------------------------------------------------------------ in the background
_lock = threading.Lock()
_running = False


def _spawn(work: Callable[[], None]) -> None:
    """Seam: tests run the work inline."""
    threading.Thread(target=work, name="sales0-activity-notes", daemon=True).start()


def read_in_background(*, retry_rules: bool = False) -> None:
    """Read the pending notes in a background thread (one at a time per process)."""
    global _running
    if not get_settings().background_note_reading:
        return
    with _lock:
        if _running:
            return
        _running = True

    def work() -> None:
        global _running
        from sales0.db.engine import session_scope

        try:
            for _ in range(200):  # bounded: 200 batches per pass
                with session_scope() as db:
                    res = read_pending(db, limit=AI_BATCH * 2, retry_rules=retry_rules)
                if res.read == 0 or res.pending <= res.read:
                    break
        except Exception:  # noqa: BLE001 - background: never crash the process
            log.warning("activity_notes_background_failed", exc_info=True)
        finally:
            with _lock:
                _running = False

    _spawn(work)


__all__ = [
    "Note", "Result", "coverage", "decide_reply", "gather", "pending", "read_by_rules", "read_in_background", "read_pending",
    "recheck_replies", "reply_clarity", "unsure_replies",
]
