"""Keyword ideas: ONE call on the strong model (``SALES0_KEYWORD_IDEAS_MODEL``, Opus) over what the searches actually
found - winning posts, noise posts and every keyword's performance - proposing new keywords and keywords to retire.

SMA-270: by default it learns from the posts of ONE offering that got a real reply or became a lead / were won (the
most engaged first; "replied" is the Metrics detection, ``services.keyword_engagement``), and needs at least one
replied enquiry in that offering. "All real enquiries" keeps the earlier behaviour (accepted or genuine posts).

The model proposes; code decides: phrases are normalised, must be 2-100 characters, may not mean the same as a keyword
we have (on, paused or removed - same words after plurals, filler and intent verbs are set aside) or another idea,
must appear in at least one engaged post and be more common there than in ignored posts, and only a few are shown.
Every left-out proposal is listed with why. Nothing is stored: the Keywords page shows the ideas as a review list the
team ticks and adds (added ones run as a trial on their first posts).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import false, select, true
from sqlalchemy.orm import Session

from sales0.agent.research.loop import PROMPTS_DIR, _env
from sales0.config import get_settings
from sales0.db.models import Enquiry, EnquiryKeywordHit, LlmCall, Offering
from sales0.errors import DomainError
from sales0.llm import LLMAuthError, LLMBadResponse, LLMClient, LLMError, LLMModelNotFound, get_llm_client
from sales0.llm.client import StructuredRequest
from sales0.logging import get_logger
from sales0.services._common import clip, now_or
from sales0.services.costs_report import ensure_within_spend_cap
from sales0.services import keyword_engagement
from sales0.services.keyword_insights import KeywordStat, keyword_stats
from sales0.services.keywords import MAX_LEN, MIN_LEN, normalize_keyword

log = get_logger("sales0.keyword_ideas")

PROMPT_VERSION = "keyword-ideas-v2"
TOOL_NAME = "record_keyword_ideas"
FATAL = (LLMAuthError, LLMModelNotFound)
MAX_NEW = 20
MAX_SHOWN = 8  # SMA-270: only a few, each backed by an engaged post
MIN_REPLIED = 1  # SMA-270: replied enquiries needed in the offering (this feature only)
LEARN = ("engaged", "all")
POOL = 500  # posts counted for "how common is this wording"
MAX_RETIRE = 10
MAX_WINNERS = 30
MAX_NOISE = 15
MAX_KEYWORDS = 200
WINNER_CLIP = 400
NOISE_CLIP = 220
SNIPPET_CLIP = 160


class _Idea(BaseModel):
    phrase: str = Field(max_length=200)
    offering: str = Field(default="", max_length=200)
    kind: str = Field(default="new", max_length=20)
    based_on: str = Field(default="", max_length=200)
    reason: str = Field(default="", max_length=400)
    evidence: list[int] = Field(default_factory=list, max_length=10)

    @field_validator("evidence", mode="before")
    @classmethod
    def _ints(cls, v: Any) -> Any:
        return [int(x) for x in v if str(x).strip().lstrip("-").isdigit()] if isinstance(v, list) else []


class _Retire(BaseModel):
    keyword: str = Field(max_length=200)
    action: str = Field(default="pause", max_length=20)
    reason: str = Field(default="", max_length=400)
    better_phrase: str = Field(default="", max_length=200)


class _Output(BaseModel):
    suggestions: list[_Idea] = Field(default_factory=list, max_length=60)
    retire: list[_Retire] = Field(default_factory=list, max_length=40)
    avoid: list[str] = Field(default_factory=list, max_length=20)


def tool_schema() -> dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "suggestions": {"type": "array", "items": {"type": "object", "properties": {
                "phrase": {"type": "string", "description": "2-6 word LinkedIn search phrase"},
                "offering": {"type": "string", "description": "exact offering name, or ''"},
                "kind": {"type": "string", "enum": ["new", "variant", "replacement"]},
                "based_on": {"type": "string", "description": "the existing keyword it varies or replaces, or ''"},
                "reason": {"type": "string"},
                "evidence": {"type": "array", "items": {"type": "integer"}, "description": "winning post numbers"},
            }, "required": ["phrase", "offering", "kind", "reason", "evidence"]}},
            "retire": {"type": "array", "items": {"type": "object", "properties": {
                "keyword": {"type": "string"}, "action": {"type": "string", "enum": ["pause", "reword"]},
                "reason": {"type": "string"}, "better_phrase": {"type": "string"},
            }, "required": ["keyword", "action", "reason"]}},
            "avoid": {"type": "array", "items": {"type": "string"}, "description": "wording that attracts noise"},
        },
        "required": ["suggestions", "retire", "avoid"],
    }  # fmt: skip


@dataclass
class Idea:
    phrase: str
    offering_id: int | None
    offering_name: str | None
    kind: str
    based_on: str
    reason: str
    evidence: list[str]
    engaged_n: int = 0  # engaged (replied / lead / won, or winning) posts that use the wording
    ignored_n: int = 0  # ignored or rejected posts that use it
    example: str = ""


@dataclass
class Retire:
    keyword_id: int
    keyword: str
    action: str
    reason: str
    better_phrase: str
    tier: str


@dataclass
class IdeasResult:
    ideas: list[Idea] = field(default_factory=list)
    retire: list[Retire] = field(default_factory=list)
    avoid: list[str] = field(default_factory=list)
    dropped: int = 0  # proposals code refused (duplicates, bad length, unknown keyword ...)
    cost_usd_micros: int = 0
    model: str | None = None
    winners: int = 0
    noise: int = 0
    learn: str = "engaged"
    offering_name: str | None = None
    replied: int = 0  # in the offering (engaged mode)
    leads: int = 0
    won: int = 0
    engaged_total: int = 0  # posts the counts are taken over
    ignored_total: int = 0
    left_out: list[tuple[str, str]] = field(default_factory=list)  # (phrase, why)


def _hits(db: Session, enquiry_ids: list[int]) -> dict[int, list[str]]:
    out: dict[int, list[str]] = {}
    if not enquiry_ids:
        return out
    for eid, text in db.execute(select(EnquiryKeywordHit.enquiry_id, EnquiryKeywordHit.keyword_text)
                                .where(EnquiryKeywordHit.enquiry_id.in_(enquiry_ids))):
        lst = out.setdefault(eid, [])
        if text not in lst and not text.startswith("watch:"):
            lst.append(text)
    return out


# ----------------------------------------------------------------------------- wording
_FILLER = {"a", "an", "the", "for", "of", "to", "in", "on", "at", "and", "or", "with", "our", "we", "my", "i", "me", "us",
           "is", "are", "be", "any", "some", "who", "can", "please", "pls", "help", "anyone", "someone", "good", "best"}
# intent words a buyer swaps freely: "need an AI trainer" means the same as "looking for an AI trainer"
_INTENT = {"need", "needed", "needs", "looking", "look", "seeking", "seek", "require", "required", "requirement", "want",
           "wanted", "search", "searching", "hiring", "hire", "find", "finding", "recommend", "recommendation", "suggest"}
_WORD = re.compile(r"[a-z0-9+#]+")


def _stem(w: str) -> str:
    if len(w) > 4 and w.endswith("ies"):
        return w[:-3] + "y"
    if len(w) > 3 and w.endswith("s") and not w.endswith("ss"):
        return w[:-1]
    return w


def _tokens(text: str) -> list[str]:
    return [_stem(w) for w in _WORD.findall((text or "").lower())]


def signature(phrase: str) -> frozenset[str]:
    """What a phrase means for duplicate checks: its content words (plurals, filler and intent verbs set aside)."""
    words = [w for w in _tokens(phrase) if w not in _FILLER]
    content = frozenset(w for w in words if w not in _INTENT)
    return content or frozenset(words)


def _uses(post_words: set[str], sig: frozenset[str]) -> bool:
    return bool(sig) and sig <= post_words


# ----------------------------------------------------------------------------- posts
def _text(t: str | None, n: int) -> str:
    return clip(" ".join((t or "").split()), n) or ""


def _of_offering(offering_id: int | None):  # type: ignore[no-untyped-def]
    if offering_id is None:
        return true()
    return (Enquiry.offering_id == offering_id) | (Enquiry.offering_id.is_(None) & (Enquiry.ai_offering_id == offering_id))


def _posts(db: Session, learn: str = "all", offering_id: int | None = None,
           eng: dict[int, keyword_engagement.Engagement] | None = None) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], list[str]]:
    """(winners for the prompt, noise for the prompt, every engaged post text, every ignored post text)."""
    if learn == "engaged":
        eng = eng or {}
        rows = db.execute(select(Enquiry.id, Enquiry.raw_text, Enquiry.review_status, Enquiry.date_added)
                          .where(Enquiry.id.in_(list(eng)) if eng else false(), _of_offering(offering_id))).all()
        rows = sorted(rows, key=lambda r: (-eng[r[0]].score, -(r[3].toordinal() if r[3] else 0), -r[0]))
        win_rows = [(i, t, rs) for i, t, rs, _d in rows]
        pool = [t or "" for _i, t, _rs in win_rows][:POOL]
    else:
        q = (select(Enquiry.id, Enquiry.raw_text, Enquiry.review_status)
             .where((Enquiry.review_status == "accepted") | ((Enquiry.ai_verdict == "genuine") & (Enquiry.review_status != "discarded")),
                    _of_offering(offering_id))
             .order_by((Enquiry.review_status == "accepted").desc(), Enquiry.date_added.desc(), Enquiry.id.desc()))
        win_rows = [tuple(r) for r in db.execute(q.limit(POOL)).all()]
        pool = [t or "" for _i, t, _rs in win_rows]
    noise_q = (select(Enquiry.id, Enquiry.raw_text)
               .where((Enquiry.review_status == "discarded") | ((Enquiry.ai_verdict == "discard") & (Enquiry.review_status != "accepted")))
               .order_by(Enquiry.date_added.desc(), Enquiry.id.desc()))
    noise_all = db.execute(noise_q.limit(POOL)).all()
    win_rows, noise_rows = win_rows[:MAX_WINNERS], noise_all[:MAX_NOISE]
    hits = _hits(db, [r[0] for r in win_rows] + [r[0] for r in noise_rows]) if learn != "engaged" else {}
    # SMA-270: in engaged mode the keyword that found a post is left out: the model reads what the buyer asks for
    winners = [{"id": i, "text": _text(t, WINNER_CLIP), "accepted": rs == "accepted", "keywords": hits.get(i, []),
                "replied": bool(eng and i in eng), "lead": bool(eng and i in eng and eng[i].lead),
                "won": bool(eng and i in eng and eng[i].won)} for i, t, rs in win_rows]
    noise = [{"id": i, "text": _text(t, NOISE_CLIP), "keywords": hits.get(i, [])} for i, t in noise_rows]
    return winners, noise, pool, [t or "" for _i, t in noise_all]


def removed_keywords(db: Session, current: set[str]) -> list[str]:
    """Keywords we used to have (they found posts) but removed since: never suggested again."""
    out: dict[str, str] = {}
    for (text,) in db.execute(select(EnquiryKeywordHit.keyword_text).distinct()):
        t = normalize_keyword(text or "")
        if t and not t.startswith("watch:") and t.lower() not in current:
            out.setdefault(t.lower(), t)
    return sorted(out.values(), key=str.lower)


# ----------------------------------------------------------------------------- what code keeps
def _clean(out: _Output, stats: list[KeywordStat], offerings: dict[str, int], names: dict[int, str],
           winners: list[dict[str, Any]], result: IdeasResult, *, removed: list[str] | None = None,
           engaged_pool: list[str] | None = None, ignored_pool: list[str] | None = None, offering_id: int | None = None) -> None:
    have = {s.text.lower() for s in stats}
    by_text = {s.text.lower(): s for s in stats}
    known: dict[frozenset[str], str] = {}
    for st in stats:
        known.setdefault(signature(st.text), f"'{st.text}' ({'on' if st.active else 'paused'})")
    for r in removed or []:
        known.setdefault(signature(r), f"'{r}' (removed)")
    eng_words = [set(_tokens(t)) for t in (engaged_pool if engaged_pool is not None else [w["text"] for w in winners])]
    eng_texts = engaged_pool if engaged_pool is not None else [w["text"] for w in winners]
    ign_words = [set(_tokens(t)) for t in (ignored_pool or [])]
    backing = "replied" if result.learn == "engaged" else "winning"
    kept: list[tuple[float, Idea]] = []

    def leave(phrase: str, why: str) -> None:
        result.dropped += 1
        result.left_out.append((phrase, why))

    for idea in out.suggestions:
        phrase = normalize_keyword(idea.phrase).strip("\"'#")
        key, sig = phrase.lower(), signature(phrase)
        if not (MIN_LEN <= len(phrase) <= MAX_LEN):
            leave(phrase or idea.phrase[:60], "too short or too long")
            continue
        if key in have or sig in known:
            leave(phrase, f"means the same as {known.get(sig) or 'a keyword we have'}")
            continue
        eng_n = sum(1 for w in eng_words if _uses(w, sig))
        ign_n = sum(1 for w in ign_words if _uses(w, sig))
        if eng_n == 0:
            leave(phrase, f"no {backing} post uses this wording")
            continue
        eng_rate = eng_n / max(len(eng_words), 1)
        ign_rate = ign_n / len(ign_words) if ign_words else 0.0
        if ign_words and ign_rate >= eng_rate:
            leave(phrase, f"just as common in ignored posts ({ign_n} of {len(ign_words)} ignored vs {eng_n} of {len(eng_words)} {backing})")
            continue
        known[sig] = f"another idea, '{phrase}'"
        have.add(key)
        oid = offering_id or offerings.get(idea.offering.strip().lower())
        evidence = [clip(winners[i - 1]["text"], SNIPPET_CLIP) or "" for i in dict.fromkeys(idea.evidence) if 1 <= i <= len(winners)]
        example = next((clip(" ".join(t.split()), SNIPPET_CLIP) or "" for t, w in zip(eng_texts, eng_words, strict=True)
                        if _uses(w, sig)), "")
        kept.append((eng_rate - ign_rate, Idea(
            phrase=phrase, offering_id=oid, offering_name=names.get(oid) if oid else None,
            kind=idea.kind if idea.kind in ("new", "variant", "replacement") else "new", based_on=clip(idea.based_on, 100) or "",
            reason=clip(idea.reason, 300) or "", evidence=evidence[:3], engaged_n=eng_n, ignored_n=ign_n, example=example)))
    kept.sort(key=lambda x: -x[0])
    for i, (_score, idea) in enumerate(kept):
        if i < MAX_SHOWN:
            result.ideas.append(idea)
        else:
            leave(idea.phrase, f"only the {MAX_SHOWN} best-backed ideas are shown")
    seen: set[int] = set()
    for r in out.retire:
        s = by_text.get(normalize_keyword(r.keyword).lower())
        if s is None or s.id in seen or len(result.retire) >= MAX_RETIRE:
            result.dropped += 1
            continue
        seen.add(s.id)
        better = normalize_keyword(r.better_phrase)
        result.retire.append(Retire(keyword_id=s.id, keyword=s.text, action="reword" if r.action == "reword" and better else "pause",
                                    reason=clip(r.reason, 300) or "", better_phrase=better[:MAX_LEN] if better.lower() not in have else "",
                                    tier=s.tier))
    result.avoid = [clip(" ".join(a.split()), 120) or "" for a in out.avoid if a.strip()][:8]


def offering_counts(db: Session) -> dict[int, keyword_engagement.OfferingCounts]:
    return keyword_engagement.by_offering(db)


def generate(db: Session, llm: LLMClient | None = None, *, focus: str = "", learn: str = "engaged", offering_id: int | None = None,
             now: datetime | None = None) -> IdeasResult:
    """One model call; flushed llm_calls row (the caller commits). Raises DomainError when the AI is unavailable, when
    the engaged mode has no offering or no replied enquiry in it, and SpendCapReached before the call;
    ``LLMAuthError`` / ``LLMModelNotFound`` propagate after their error row."""
    settings = get_settings()
    stamp = now_or(now)
    learn = learn if learn in LEARN else "engaged"
    offering_rows = list(db.scalars(select(Offering).where(Offering.active.is_(True)).order_by(Offering.sort_order, Offering.id)))
    offerings = {o.name.strip().lower(): o.id for o in offering_rows}
    names = {o.id: o.name for o in db.scalars(select(Offering))}
    if offering_id is not None and offering_id not in names:
        raise DomainError("offering_not_found", "That offering no longer exists.", 400)
    eng: dict[int, keyword_engagement.Engagement] | None = None
    counts = keyword_engagement.OfferingCounts()
    if learn == "engaged":
        if offering_id is None:
            raise DomainError("pick_offering", "Pick an offering: ideas are learned one offering at a time.", 400)
        eng = keyword_engagement.engagement(db)
        counts = keyword_engagement.by_offering(db, eng).get(offering_id) or keyword_engagement.OfferingCounts()
        if counts.replied < MIN_REPLIED:
            raise DomainError("too_few_replies", f"{names[offering_id]} has no enquiry that got a real reply yet. Ideas from replies need "
                              f"at least {MIN_REPLIED}; try \"All real enquiries\" instead.", 400)
    ensure_within_spend_cap(db, stamp)
    all_stats = keyword_stats(db)  # duplicates are checked against EVERY keyword; the prompt gets the top MAX_KEYWORDS
    stats = sorted(all_stats, key=lambda s: (-s.accepted, -s.relevant, s.text.lower()))[:MAX_KEYWORDS]
    removed = removed_keywords(db, {s.text.lower() for s in all_stats})
    winners, noise, engaged_pool, ignored_pool = _posts(db, learn, offering_id, eng)
    prompt_offerings = [o for o in offering_rows if offering_id is None or o.id == offering_id]
    user = _env().get_template("keyword_ideas_user.md.j2").render(
        offerings=[{"name": o.name, "description": clip(" ".join((o.description or "").split()), 300)} for o in prompt_offerings],
        keywords=stats, removed=removed[:MAX_KEYWORDS], winners=winners, noise=noise, learn=learn,
        offering=names.get(offering_id) if offering_id else "", focus=clip(" ".join((focus or "").split()), 300) or "",
        max_new=MAX_NEW if learn == "all" else MAX_SHOWN * 2, max_retire=MAX_RETIRE,
    ).strip() + "\n"  # fmt: skip
    req = StructuredRequest(
        feature="suggest", system=(PROMPTS_DIR / "keyword_ideas_system.md").read_text(encoding="utf-8").strip() + "\n",
        messages=[{"role": "user", "content": user}], tool_name=TOOL_NAME,
        tool_description="Record new keyword ideas, keywords to retire and wording to avoid.",
        input_schema=tool_schema(), max_tokens=settings.keyword_ideas_max_tokens, prompt_version=PROMPT_VERSION,
        log_context={"input_summary": f"keyword ideas ({learn}, {len(stats)} keywords, {len(winners)} posts)"},
        model=settings.keyword_ideas_model,
    )  # fmt: skip

    def row(status: str, resp: Any = None, exc: Exception | None = None) -> LlmCall:
        return LlmCall(
            feature="suggest", model=(resp.model if resp else settings.keyword_ideas_model)[:100], prompt_version=PROMPT_VERSION,
            input_tokens=resp.input_tokens if resp else 0, output_tokens=resp.output_tokens if resp else 0,
            cost_usd_micros=resp.cost_usd_micros if resp else 0, latency_ms=resp.latency_ms if resp else None, status=status,
            error_type=str(getattr(exc, "error_type", type(exc).__name__))[:100] if exc else None,
            request_id=(resp.request_id or "")[:100] or None if resp else None, created_at=stamp,
        )  # fmt: skip

    try:
        resp = (llm or get_llm_client()).structured(req)
    except FATAL as exc:
        db.add(row("error", exc=exc))
        db.flush()
        raise
    except LLMError as exc:
        db.add(row("error", exc=exc))
        db.flush()
        raise DomainError("ideas_failed", "The AI service is unavailable right now. Try again in a minute.", 502) from exc
    db.add(row("ok", resp))
    db.flush()
    result = IdeasResult(cost_usd_micros=resp.cost_usd_micros, model=resp.model, winners=len(winners), noise=len(noise), learn=learn,
                         offering_name=names.get(offering_id) if offering_id else None, replied=counts.replied, leads=counts.leads,
                         won=counts.won, engaged_total=len(engaged_pool), ignored_total=len(ignored_pool))
    try:
        if resp.tool_input is None:
            raise LLMBadResponse("no record_keyword_ideas call")
        out = _Output.model_validate(resp.tool_input)
    except (ValidationError, LLMBadResponse) as exc:
        log.warning("keyword_ideas_invalid", error=str(exc).splitlines()[0][:160])
        raise DomainError("ideas_failed", "The AI answer could not be used. Try again.", 502) from exc
    _clean(out, all_stats, offerings, names, winners, result, removed=removed, engaged_pool=engaged_pool,
           ignored_pool=ignored_pool, offering_id=offering_id)
    log.info("keyword_ideas", learn=learn, ideas=len(result.ideas), retire=len(result.retire), dropped=result.dropped,
             cost=result.cost_usd_micros, winners=len(winners), noise=len(noise))
    return result


__all__ = ["LEARN", "MIN_REPLIED", "Idea", "IdeasResult", "Retire", "generate", "offering_counts", "signature", "tool_schema"]
