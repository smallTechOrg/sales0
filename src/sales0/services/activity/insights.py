"""SMA-69: the Digest's daily read - what worked, what didn't, what changed, where companies get stuck.

Each insight is computed from the same facts as Metrics (``outcomes``): the last 4 weeks against the 4 before. It shows:

* **Observed**: the cited numbers.
* **Sample**: a size label for every insight. Below ``MIN_SAMPLE`` there is never a recommendation, only "watching".
* **Reading**: the interpretation, kept apart from the numbers. The AI writes it when it is set up. A reading that
  cites a number not in the observed lines is dropped for the rules' reading.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.clock import ensure_utc
from sales0.db.models import ActivityEvent, LlmCall, Prospect, StageEvent
from sales0.db.models.analytics import MIN_CONFIDENCE
from sales0.logging import get_logger
from sales0.services.activity import outcomes

log = get_logger("sales0.activity.insights")

MIN_SAMPLE = 20  # below this: no recommendation
GOOD_SAMPLE = 50
GAP_POINTS = 10  # a qualified-share gap worth calling out, in percentage points
STUCK_DAYS = 14
PROMPT_VERSION = "digest-insights-v1"
PROMPTS_DIR = Path(__file__).resolve().parents[2] / "prompts"


@dataclass
class Insight:
    key: str
    tag: str  # Worked | Didn't work | Change | Bottleneck | From notes | Watching
    headline: str
    observed: list[str]
    n: int
    reading: str
    reading_by: str = "rules"  # rules | ai
    basis: str = ""
    href: str = "/metrics/outcomes"
    extra: dict[str, Any] = field(default_factory=dict)

    @property
    def sample(self) -> str:
        if self.n >= GOOD_SAMPLE:
            return f"Moderate sample, n={self.n}"
        if self.n >= MIN_SAMPLE:
            return f"Small sample, n={self.n}"
        return f"Too few to judge, n={self.n}"

    @property
    def sample_level(self) -> str:
        return "good" if self.n >= GOOD_SAMPLE else ("warn" if self.n >= MIN_SAMPLE else "low")

    @property
    def strong_allowed(self) -> bool:
        return self.n >= MIN_SAMPLE

    def item(self) -> dict[str, Any]:
        """The digest item: ``text`` (headline and numbers, for the e-mail / plain text) plus the parts for the page."""
        return {"text": f"{self.headline} ({self.sample}). " + " ".join(self.observed), "href": self.href,
                "insight": {"tag": self.tag, "headline": self.headline, "observed": self.observed, "sample": self.sample,
                            "sample_level": self.sample_level, "reading": self.reading, "reading_by": self.reading_by,
                            "basis": self.basis}}


def _pct(a: int, b: int) -> int:
    return round(100 * a / b) if b else 0


def _breakdown_insights(cur: outcomes.Outcomes) -> list[Insight]:
    out: list[Insight] = []
    total = sum(r.enquiries for r in cur.breakdowns.get("Source", []))
    qual = sum(r.qualified or 0 for r in cur.breakdowns.get("Source", []))
    overall = _pct(qual, total)
    for dim in ("Source", "Keyword group"):
        rows = [r for r in cur.breakdowns.get(dim, []) if r.qualified is not None]
        big = [r for r in rows if r.enquiries >= MIN_SAMPLE]
        if len(big) >= 1 and total:
            best = max(big, key=lambda r: (r.qualified or 0) / r.enquiries)
            worst = min(big, key=lambda r: (r.qualified or 0) / r.enquiries)
            b, w = _pct(best.qualified or 0, best.enquiries), _pct(worst.qualified or 0, worst.enquiries)
            if b - overall >= GAP_POINTS or (len(big) > 1 and b - w >= GAP_POINTS):
                out.append(Insight(
                    f"worked_{dim}", "Worked", f'{dim} "{best.label}" gave the highest qualified share',
                    [f"{best.label}: {best.enquiries} enquiries, {best.qualified} qualified ({b}%).",
                     f"All enquiries: {total}, {qual} qualified ({overall}%)."], best.enquiries,
                    f'"{best.label}" is finding a closer match than the rest. Keep it running and compare again next week.',
                    basis="Enquiry records, review history, keyword attribution"))
            if worst is not best and overall - w >= GAP_POINTS:
                out.append(Insight(
                    f"didnt_{dim}", "Didn't work", f'{dim} "{worst.label}" mostly brings enquiries that are not a fit',
                    [f"{worst.label}: {worst.enquiries} enquiries, {worst.qualified} qualified ({w}%), {worst.meetings} meetings.",
                     f"All enquiries: {overall}% qualified."], worst.enquiries,
                    f'Look at the discard reasons for "{worst.label}" and narrow its search terms.',
                    basis="Enquiry records, discard reasons, keyword attribution"))
        for r in rows:
            if r.enquiries < MIN_SAMPLE and r.enquiries >= 3 and total and _pct(r.qualified or 0, r.enquiries) - overall >= 15:
                out.append(Insight(
                    f"watch_{dim}_{r.label}", "Watching", f'{dim} "{r.label}" looks promising but is small',
                    [f"{r.label}: {r.enquiries} enquiries, {r.qualified} qualified, {r.meetings} meetings."], r.enquiries,
                    f"No recommendation yet. The digest mentions it again once it has {MIN_SAMPLE} enquiries.",
                    basis="Enquiry records, keyword attribution"))
    return out


def _change_insights(cur: outcomes.Outcomes, prev: outcomes.Outcomes) -> list[Insight]:
    out: list[Insight] = []
    now_t = {t.key: t for t in cur.tiles}
    added, before = now_t["enquiries_added"].events, now_t["enquiries_added"].prev_events
    if added or before:
        change = _pct(added - before, before) if before else 100
        n = added + before
        moved = abs(change) >= 20 and n >= MIN_SAMPLE
        out.append(Insight(
            "change_enquiries", "Change", f"Enquiries added {'rose' if added > before else 'fell' if added < before else 'held'}: {added} against {before}",
            [f"Last 4 weeks: {added} enquiries added.", f"The 4 weeks before: {before}."], n,
            ("A real shift: check which source moved in the breakdown." if moved
             else "Within the normal week-to-week swing; no change recommended."), basis="Enquiry records"))
    prev_ch = {r.label: r for r in prev.breakdowns.get("Outreach channel", [])}
    for r in cur.breakdowns.get("Outreach channel", []):
        p = prev_ch.get(r.label)
        if not p or r.reply_rate is None or p.reply_rate is None or abs(r.reply_rate - p.reply_rate) < 5:
            continue
        n = r.contacted + p.contacted
        out.append(Insight(
            f"change_reply_{r.label}", "Change", f"{r.label} reply rate went from {p.reply_rate}% to {r.reply_rate}%",
            [f"The 4 weeks before: {p.replied} replies from {p.contacted} companies ({p.reply_rate}%).",
             f"Last 4 weeks: {r.replied} replies from {r.contacted} companies ({r.reply_rate}%)."], n,
            "Compare the messages sent in the two periods before changing the channel." if n >= MIN_SAMPLE
            else "Too few to act on; check again next week.", basis="Stage history, follow-ups and notes"))
    return out


def _bottleneck(db: Session, cur: outcomes.Outcomes, end: datetime) -> list[Insight]:
    out: list[Insight] = []
    steps = [s for s in cur.funnel if s.pct_prev is not None]
    prevs = {s.key: p for p, s in zip(cur.funnel, cur.funnel[1:], strict=False)}
    usable = [s for s in steps if prevs[s.key].count >= 5]
    if usable:
        worst = min(usable, key=lambda s: s.pct_prev or 0)
        before = prevs[worst.key]
        obs = [f"{before.label} to {worst.label.lower()}: {worst.pct_prev}% ({worst.count} of {before.count})."]
        if before.median_days is not None:
            obs.append(f"Median time in {before.label}: {before.median_days} days.")
        out.append(Insight("bottleneck_stage", "Bottleneck", f"Most companies drop out between {before.label} and {worst.label}",
                           obs, before.count, "Follow-up timing at this stage is the likeliest lever.",
                           basis="Stage history, follow-ups"))
    # open prospects already contacted with nothing logged for 14 days
    cutoff = ensure_utc(end) - timedelta(days=STUCK_DAYS)
    open_ids = {pid: cid for pid, cid in db.execute(select(Prospect.id, Prospect.company_id).where(
        Prospect.status == "open", Prospect.stage != "new"))}
    if open_ids:
        recent_stage = {pid for pid in db.scalars(select(StageEvent.prospect_id).where(StageEvent.occurred_at >= cutoff,
                                                                                      StageEvent.prospect_id.in_(list(open_ids))))}
        recent_act = {pid for pid in db.scalars(select(ActivityEvent.prospect_id).where(ActivityEvent.happened_on >= cutoff.date(),
                                                                                       ActivityEvent.prospect_id.in_(list(open_ids))))}
        stuck = set(open_ids) - recent_stage - recent_act
        if stuck:
            n_s = len(stuck)
            out.append(Insight("bottleneck_stuck", "Bottleneck",
                               f"{n_s} contacted {'company has' if n_s == 1 else 'companies have'} had no follow-up for {STUCK_DAYS} days",
                               [f"{len(stuck)} of {len(open_ids)} open, contacted prospects have nothing logged since "
                                f"{cutoff.date().isoformat()}."], len(open_ids),
                               "They are listed on the Inbox and the pipeline; a follow-up now is cheaper than a new enquiry.",
                               basis="Stage history, follow-ups and notes", href="/home"))
    return out


def _notes_insight(db: Session, cur: outcomes.Outcomes) -> list[Insight]:
    pricing = {f.company_id for f in cur.facts if f.metric in ("pricing", "outreach_pricing") and f.company_id}
    contacted = {f.company_id for f in cur.facts if f.metric in ("enquiries_contacted", "outreach_started") and f.company_id}
    if not pricing or not contacted:
        return []
    leads = {cid for cid in db.scalars(select(StageEvent.company_id).where(StageEvent.entity == "lead", StageEvent.from_stage.is_(None)))}
    p_lead = len(pricing & leads)
    rest = contacted - pricing
    r_lead = len(rest & leads)
    notes_read = db.scalar(select(ActivityEvent.id).where(ActivityEvent.confidence >= MIN_CONFIDENCE).limit(1))
    if notes_read is None:
        return []
    better = _pct(p_lead, len(pricing)) > _pct(r_lead, len(rest))
    headline = ("Companies that ask about pricing became leads more often" if better
                else "Asking about pricing did not make companies more likely to become leads")
    return [Insight("notes_pricing", "From notes", headline,
                    [f"Companies with a pricing question in the notes: {p_lead} of {len(pricing)} became leads ({_pct(p_lead, len(pricing))}%).",
                     f"Contacted companies without one: {r_lead} of {len(rest)} ({_pct(r_lead, len(rest))}%)."],
                    len(pricing) + len(rest), ("Move companies that ask about pricing up the follow-up queue." if better
                                               else "Pricing questions are not a signal on their own here; keep the usual order."),
                    basis="Follow-ups and notes read in the background, stage history")]


# ------------------------------------------------------------------------------------------------ the AI reading
def _schema() -> dict[str, Any]:
    return {"type": "object", "properties": {"readings": {"type": "array", "items": {
        "type": "object", "properties": {"key": {"type": "string"}, "reading": {"type": "string"}}, "required": ["key", "reading"]}}},
        "required": ["readings"]}


def _ai_readings(db: Session, llm: Any, items: list[Insight]) -> None:
    from sales0.llm import LLMError
    from sales0.llm.client import StructuredRequest
    from sales0.llm.provider import active_model
    from sales0.services.digest import unsupported_numbers

    payload = [{"key": i.key, "tag": i.tag, "headline": i.headline, "observed": i.observed, "n": i.n,
                "recommendation_allowed": i.strong_allowed} for i in items]
    req = StructuredRequest(
        feature="summary", system=(PROMPTS_DIR / "digest_insights_system.md").read_text(encoding="utf-8").strip() + "\n",
        messages=[{"role": "user", "content": json.dumps(payload, ensure_ascii=False)}], tool_name="write_readings",
        tool_description="One short reading per insight.", input_schema=_schema(), max_tokens=200 + 120 * len(items),
        prompt_version=PROMPT_VERSION, log_context={"input_summary": f"{len(items)} digest insights"},
    )  # fmt: skip
    stamp = datetime.now(UTC)
    try:
        resp = llm.structured(req)
    except LLMError as exc:
        db.add(LlmCall(feature="summary", model=active_model(), prompt_version=PROMPT_VERSION, status="error",
                       error_type=str(getattr(exc, "error_type", type(exc).__name__))[:100], created_at=stamp))
        db.flush()
        return
    db.add(LlmCall(feature="summary", model=resp.model[:100], prompt_version=PROMPT_VERSION, input_tokens=resp.input_tokens,
                   output_tokens=resp.output_tokens, cost_usd_micros=resp.cost_usd_micros, latency_ms=resp.latency_ms, status="ok",
                   created_at=stamp))
    db.flush()
    by_key = {i.key: i for i in items}
    for r in (resp.tool_input or {}).get("readings") or []:
        i = by_key.get(str(r.get("key")))
        text = " ".join(str(r.get("reading") or "").split())[:400]
        if i is None or not text or not i.strong_allowed:
            continue  # below the minimum sample the rules' "no recommendation" stands
        if unsupported_numbers(text, " ".join(i.observed) + f" {i.n}"):
            continue  # a reading may only cite the observed numbers
        i.reading, i.reading_by = text, "ai"


def _llm(db: Session) -> Any:
    """Seam: tests replace it (None = rules only)."""
    from sales0.services.activity.notes import _ai_ready, _llm as client

    return client() if _ai_ready(db) else None


def build(db: Session, *, end: datetime, llm: Any = "default", offering_id: int | None = None) -> list[Insight]:
    cur = outcomes.build(db, period="4w", offering_id=offering_id, now=end - timedelta(seconds=1))
    prev = outcomes.build(db, period="4w", offering_id=offering_id, now=cur.start - timedelta(seconds=1))
    items = _breakdown_insights(cur) + _change_insights(cur, prev) + _bottleneck(db, cur, end) + _notes_insight(db, cur)
    for i in items:
        if not i.strong_allowed and i.tag not in ("Watching", "Change"):
            i.reading = f"No recommendation: n={i.n} is below {MIN_SAMPLE}. Watching."
    client = _llm(db) if isinstance(llm, str) else llm
    if client is not None and items:
        try:
            _ai_readings(db, client, items)
        except Exception:  # noqa: BLE001 - the observed numbers stand without the AI
            log.warning("digest_insights_ai_failed", exc_info=True)
    return items


__all__ = ["GOOD_SAMPLE", "MIN_SAMPLE", "Insight", "build"]
