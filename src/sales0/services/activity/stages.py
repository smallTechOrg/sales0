"""SMA-69: ``stage_events`` - every stage change as one row, derived from the timeline and the enquiry history.

Incremental and idempotent: each source row (``timeline_events.id`` / ``status_history.id``) gives at most one stage
event (unique ``origin, origin_id``) and a high-water mark in ``app_meta`` skips what was already read. ``sync`` runs at
startup (the backfill), nightly and before Metrics is built, so the table follows the timeline within a page load.

Stage vocabulary (today's names; retired lead stages mapped: Meeting scheduled / Assessment / Proposal sent /
Interviews -> Engaged, New -> Qualified):

* enquiry  - ``accepted`` | ``discarded`` (the review), then its deal status (contacted ... won / lost / no_response)
* prospect - ``new`` / ``contacted`` / ``follow_up`` / ``final_follow_up``, ``closed``, ``reopened``
* lead     - ``qualified`` / ``engaged`` / ``on_hold``, ``won``, ``lost`` / ``no_response`` (closed = Lost)
* customer - ``customer`` (a customer record was created)
* company  - ``closed`` (an off-ramp), ``reopened``, or the stage a mistaken customer was undone to
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from sales0.db.models import AppMeta, Enquiry, Lead, Prospect, StageEvent, StatusHistory, TeamMember, TimelineEvent
from sales0.db.models.enums_crm import PROSPECT_STAGES, canonical_stage
from sales0.logging import get_logger
from sales0.services.activity.reasons import categorize

log = get_logger("sales0.activity.stages")

TIMELINE_KEY = "stage_events_timeline_upto"
HISTORY_KEY = "stage_events_history_upto"
KINDS = ("stage_change", "lead_created", "lead_stage", "client_created")
BATCH = 2000
CLOSED_STAGES = ("closed", "discarded", "lost", "no_response")
LEAD_ORDER = ("qualified", "engaged", "on_hold", "won")
ENQUIRY_ORDER = ("open", "contacted", "follow_up", "final_follow_up", "qualified", "engaged", "won")
LEGACY_LEAD = {"new": "qualified"}


def _lead_stage(value: Any) -> str | None:
    v = canonical_stage(str(value)) if value else None
    return LEGACY_LEAD.get(v, v) if v else None


def trigger_of(actor: str | None, data: dict) -> str:
    a = (actor or "").strip().lower()
    if data.get("rule") or a.startswith("sheet") or data.get("source") == "sheet":
        return "sheet"
    if data.get("source") == "reply" or data.get("opened_by") == "reply":
        return "reply"
    if a in ("", "system", "auto") or a.startswith(("auto", "system")):
        return "system"
    return "person"


def _backward(order: tuple[str, ...], frm: str | None, to: str | None) -> bool:
    return bool(frm and to and frm in order and to in order and order.index(to) < order.index(frm))


def _from_timeline(te: TimelineEvent, lead_prospect: dict[int, tuple[int, int | None]]) -> dict[str, Any] | None:
    d: dict[str, Any] = te.data or {}
    out: dict[str, Any] = {"entity": te.subject_type, "entity_id": te.subject_id, "from_stage": None, "to_stage": None,
                           "channel": d.get("channel"), "reason_text": None, "manual_override": False}
    if te.kind == "lead_created":
        out.update(entity="lead", to_stage=_lead_stage(d.get("stage")) or "qualified")
    elif te.kind == "lead_stage":
        out.update(entity="lead", from_stage=_lead_stage(d.get("from")), to_stage=_lead_stage(d.get("to")))
        out["manual_override"] = _backward(LEAD_ORDER, out["from_stage"], out["to_stage"])
        if out["to_stage"] in CLOSED_STAGES:
            out["reason_text"] = d.get("outcome_note") or d.get("note") or out["to_stage"].replace("_", " ")
    elif te.kind == "client_created":
        if d.get("legacy") or "Legacy" in (te.body or ""):
            return None
        out.update(entity="customer", to_stage="customer")
    elif te.subject_type == "prospect":
        if d.get("status") == "closed" or d.get("closed_reason"):
            out.update(to_stage="closed", reason_text=str(d.get("reason") or d.get("closed_reason") or "")[:500])
        elif d.get("status") == "open" and "was" in d:
            out.update(from_stage="closed", to_stage="reopened", manual_override=True)
        elif d.get("to"):
            frm, to = canonical_stage(d.get("from")), canonical_stage(d.get("to"))
            out.update(from_stage=frm, to_stage=to, manual_override=_backward(PROSPECT_STAGES, frm, to))
        elif d.get("contacted_at") and str(te.body or "").startswith("Contact date recorded"):
            out.update(from_stage="new", to_stage="contacted")
        else:
            return None
    elif te.subject_type == "enquiry":
        if not d.get("to"):
            return None
        frm, to = canonical_stage(d.get("from")), canonical_stage(d.get("to"))
        out.update(from_stage=frm, to_stage=to, manual_override=_backward(ENQUIRY_ORDER, frm, to))
        if to in CLOSED_STAGES:
            out["reason_text"] = d.get("note") or to.replace("_", " ")
    elif te.subject_type == "company":
        if d.get("off_ramp"):
            out.update(to_stage="closed", reason_text=f"{d['off_ramp']}" + (f": {te.body.split(' - ', 1)[1]}" if " - " in (te.body or "") else ""))
        elif d.get("reopened"):
            out.update(from_stage="closed", to_stage="reopened", manual_override=True)
        elif d.get("undo_client"):
            out.update(from_stage="customer", to_stage=str(d.get("to") or "lead")[:20], manual_override=True)
        else:
            return None
    else:
        return None
    if not out["to_stage"] or (out["from_stage"] == out["to_stage"]):
        return None
    if d.get("note") and not out["reason_text"] and out["to_stage"] in CLOSED_STAGES:
        out["reason_text"] = d["note"]
    if out["entity"] == "lead" and te.subject_id in lead_prospect:
        out["_prospect"], out["_company"] = lead_prospect[te.subject_id]
    return out


def _meta(db: Session, key: str) -> int:
    row = db.get(AppMeta, key)
    try:
        return int(row.value) if row else 0
    except ValueError:
        return 0


def _set_meta(db: Session, key: str, value: int) -> None:
    row = db.get(AppMeta, key)
    if row is None:
        db.add(AppMeta(key=key, value=str(value)))
    else:
        row.value = str(value)


def _insert(db: Session, ev: StageEvent) -> bool:
    try:
        with db.begin_nested():
            db.add(ev)
            db.flush()
        return True
    except IntegrityError:  # another process derived it first
        return False


def _sync_timeline(db: Session) -> int:
    upto = _meta(db, TIMELINE_KEY)
    added = 0
    while True:
        rows = list(db.scalars(
            select(TimelineEvent).where(TimelineEvent.id > upto, TimelineEvent.kind.in_(KINDS)).order_by(TimelineEvent.id).limit(BATCH)
        ))
        if not rows:
            break
        lead_ids = {r.subject_id for r in rows if r.subject_type == "lead"}
        lead_prospect = {lid: (pid, cid) for lid, pid, cid in db.execute(
            select(Lead.id, Lead.prospect_id, Lead.company_id).where(Lead.id.in_(lead_ids)))} if lead_ids else {}
        for te in rows:
            got = _from_timeline(te, lead_prospect)
            if got is None:
                continue
            reason = got["reason_text"]
            ev = StageEvent(
                entity=got["entity"], entity_id=got["entity_id"], company_id=te.company_id or got.get("_company"),
                prospect_id=te.prospect_id or got.get("_prospect"), enquiry_id=te.enquiry_id,
                from_stage=got["from_stage"], to_stage=str(got["to_stage"])[:20], occurred_at=te.occurred_at,
                trigger=trigger_of(te.actor, te.data or {}), actor=(te.actor or "system")[:80], actor_member_id=te.actor_member_id,
                manual_override=bool(got["manual_override"]), channel=(str(got["channel"])[:20] if got["channel"] else None),
                reason_category=categorize(reason) if got["to_stage"] in CLOSED_STAGES else None,
                reason_text=str(reason)[:500] if reason else None, origin="timeline", origin_id=te.id,
            )
            added += _insert(db, ev)
        upto = rows[-1].id
        _set_meta(db, TIMELINE_KEY, upto)
        db.flush()
    return added


def _sync_history(db: Session) -> int:
    """The enquiry review (accepted / discarded) lives in ``status_history``."""
    upto = _meta(db, HISTORY_KEY)
    added = 0
    while True:
        rows = db.execute(
            select(StatusHistory, Enquiry.id, Enquiry.company_id, Enquiry.prospect_id, Enquiry.discard_reason, TeamMember.name)
            .outerjoin(Enquiry, Enquiry.id == StatusHistory.entity_id)
            .outerjoin(TeamMember, TeamMember.id == StatusHistory.actor_user_id)
            .where(StatusHistory.id > upto, StatusHistory.entity_type == "enquiry", StatusHistory.field == "review_status")
            .order_by(StatusHistory.id).limit(BATCH)
        ).all()
        if not rows:
            break
        for h, enquiry_id, company_id, prospect_id, discard_reason, member_name in rows:
            if h.to_value not in ("accepted", "discarded") or h.from_value == h.to_value:
                continue
            auto = (h.note or "").startswith("auto")
            reason = (discard_reason or h.note) if h.to_value == "discarded" else None
            ev = StageEvent(
                entity="enquiry", entity_id=h.entity_id, company_id=company_id, prospect_id=prospect_id, enquiry_id=enquiry_id,
                from_stage=h.from_value, to_stage=h.to_value, occurred_at=h.changed_at,
                trigger="system" if auto else ("person" if h.actor_user_id else "system"),
                actor=(member_name or ("auto" if auto else "team"))[:80], actor_member_id=h.actor_user_id,
                manual_override=h.from_value in ("accepted", "discarded"),
                reason_category=categorize(reason) if h.to_value == "discarded" else None,
                reason_text=str(reason)[:500] if reason else None, origin="history", origin_id=h.id,
            )
            added += _insert(db, ev)
        upto = rows[-1][0].id
        _set_meta(db, HISTORY_KEY, upto)
        db.flush()
    return added


def _fill_companies(db: Session) -> None:
    """A row derived before its prospect had a company gets the company once it has one."""
    for ev in db.scalars(select(StageEvent).where(StageEvent.company_id.is_(None), StageEvent.prospect_id.is_not(None)).limit(500)):
        cid = db.scalar(select(Prospect.company_id).where(Prospect.id == ev.prospect_id))
        if cid:
            ev.company_id = cid
    db.flush()


def sync(db: Session) -> int:
    """Derive the stage events not derived yet. Returns how many were added. Never raises for one bad row."""
    added = _sync_timeline(db) + _sync_history(db)
    _fill_companies(db)
    if added:
        log.info("stage_events_synced", added=added)
    return added


__all__ = ["CLOSED_STAGES", "sync", "trigger_of"]
