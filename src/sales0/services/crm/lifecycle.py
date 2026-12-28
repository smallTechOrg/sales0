"""The company lifecycle: the ONE service the UI / routes use to move a company between stages.

A company is the main record; Prospect -> Lead -> Client are its stages and ``not_interested`` / ``dormant`` /
``do_not_contact`` / ``lost_client`` its off-ramps (spec/capabilities/domain-model.md). The stage columns on
``companies`` are a projection of the prospect / lead / client rows (``sales0.db.company_projection``); every action
here goes through the existing ledger services (so follow-up scheduling, tracking, timeline entries and the Won -> Client
path stay exactly as they were) and the projection then updates the company in the same transaction.

Nothing here moves a company by itself: the app only SUGGESTS a lead (``suggest_lead``), a person accepts or dismisses.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.db import company_projection
from sales0.db.models import Client, Company, Lead, Prospect
from sales0.db.models.enums_crm import (
    COMPANY_ONLY_OFF_RAMPS,
    COMPANY_STAGES,
    COMPANY_SUB_STATUSES,
    OFF_RAMPS,
    QUIET_OFF_RAMPS,
    PROSPECT_STAGES,
    canonical_stage,
)
from sales0.errors import DomainError
from sales0.services._common import now_or, not_found
from sales0.services.crm import followups, leads, prospects, timeline
from sales0.services.crm._common import invalid
from sales0.services.crm.actor import SYSTEM, TEAM, Actor
from sales0.services.crm.stages import RETIRED_LABELS
from sales0.services.crm.stages import STAGE_LABELS as STAGE_LABELS_

STAGE_LABELS = {"prospect": "Prospect", "lead": "Lead", "client": "Customer"}
SUB_LABELS = {**STAGE_LABELS_, **RETIRED_LABELS, "active": "Active"}
# SMA-281: the lead's outcome note when a person closes it without typing why (metrics sort closed reasons by this text)
QUIET_NOTES = {"no_response": "No response after the follow-ups", "dormant": "Went quiet (dormant)"}
OFF_RAMP_LABELS = {
    "not_interested": "Not interested", "no_response": "No response", "dormant": "Dormant", "do_not_contact": "Do not contact",
    "lost_client": "Lost customer",
}
# off-ramps a person may choose per stage (do_not_contact is always available)
OFF_RAMPS_BY_STAGE = {
    "prospect": ("not_interested", "no_response", "dormant", "do_not_contact"),
    "lead": ("not_interested", "no_response", "dormant", "do_not_contact"),
    "client": ("lost_client", "do_not_contact"),
}


def stage_label(stage: str | None) -> str:
    return STAGE_LABELS.get(stage or "", "Not in pipeline")


def sub_label(sub: str | None) -> str:
    return SUB_LABELS.get(sub or "", (sub or "").replace("_", " ").capitalize())


def company_row(db: Session, company_id: int) -> Company:
    row = db.get(Company, company_id)
    if row is None:
        raise not_found()
    return row


def _refresh(db: Session, row: Company) -> None:
    db.flush()
    db.refresh(row)


# ---------------------------------------------------------------------------- ledger access
def ledger_prospects(db: Session, company_id: int) -> list[Prospect]:
    return list(db.scalars(select(Prospect).where(Prospect.company_id == company_id).order_by(Prospect.id)))


def primary_prospect(db: Session, company_id: int) -> Prospect | None:
    """The prospect row company-level actions apply to: the open one furthest along, else a converted one (it has the
    lead), else the most recently closed one (``primary.primary_order``, which the boards use too)."""
    from sales0.services.crm.primary import primary_order

    return db.scalars(select(Prospect).where(Prospect.company_id == company_id).order_by(*primary_order()).limit(1)).first()


def ensure_ledger(db: Session, company_id: int, *, actor: Actor = TEAM, now: datetime | None = None) -> Prospect:
    """The company's primary prospect row, created (stage ``new``) when the company has none yet."""
    p = primary_prospect(db, company_id)
    if p is not None:
        return p
    co = company_row(db, company_id)
    stamp = now_or(now)
    p = Prospect(
        kind="company_enquiry", name=co.name[:200], company_id=co.id, stage="new", stage_source="app", status="open",
        source="manual", actor=actor.label[:80], actor_member_id=actor.member_id, created_at=stamp, updated_at=stamp,
    )
    db.add(p)
    db.flush()
    timeline.add_event(db, subject_type="prospect", subject_id=p.id, kind="created", body="Company added to the pipeline.",
                       data={"source": "manual"}, actor=actor, occurred_at=stamp, company_id=co.id, prospect_id=p.id)
    _refresh(db, co)
    return p


def open_leads_of(db: Session, company_id: int) -> list[Lead]:
    """Every open lead of the company, newest first."""
    return list(db.scalars(
        select(Lead).where(Lead.closed_at.is_(None), (Lead.company_id == company_id) | Lead.prospect_id.in_(
            select(Prospect.id).where(Prospect.company_id == company_id))).order_by(Lead.id.desc())
    ))


def open_lead_of(db: Session, company_id: int) -> Lead | None:
    return db.scalar(
        select(Lead).where(Lead.closed_at.is_(None), (Lead.company_id == company_id) | Lead.prospect_id.in_(
            select(Prospect.id).where(Prospect.company_id == company_id))).order_by(Lead.id.desc()).limit(1)
    )


# ---------------------------------------------------------------------------- guards
def ensure_contactable(db: Session, *, company_id: int | None = None, prospect_id: int | None = None) -> None:
    """Raise when the company is Do not contact: blocks ALL outreach, drafting, sending and follow-up drafting."""
    if company_id is None and prospect_id is not None:
        company_id = db.scalar(select(Prospect.company_id).where(Prospect.id == prospect_id))
    if company_id is None:
        return
    off = db.scalar(select(Company.off_ramp).where(Company.id == company_id))
    if off == "do_not_contact":
        raise DomainError("do_not_contact", "This company is marked Do not contact - nothing can be drafted or sent to it. "
                          "An admin can reopen it.", 409)


# ---------------------------------------------------------------------------- stage actions
def set_prospect_status(db: Session, company_id: int, sub_status: str, *, actor: Actor = TEAM, note: str | None = None,
                        now: datetime | None = None) -> Company:
    """Move a PROSPECT company along the outreach cadence (new .. final follow-up)."""
    sub_status = canonical_stage(sub_status) or sub_status
    if sub_status not in PROSPECT_STAGES:
        raise invalid("stage_invalid", "Choose a valid status.")
    co = company_row(db, company_id)
    if co.stage != "prospect" or co.off_ramp:
        raise DomainError("stage_invalid", "Only an active prospect has an outreach status.", 409)
    ensure_contactable(db, company_id=company_id)
    p = primary_prospect(db, company_id)
    assert p is not None
    prospects.move_stage(db, p.id, sub_status, actor=actor, note=note, now=now)
    _refresh(db, co)
    return co


def add_to_pipeline(db: Session, company_id: int, *, actor: Actor = TEAM, now: datetime | None = None) -> Company:
    """A known company (no stage yet) becomes a prospect / new."""
    co = company_row(db, company_id)
    if co.stage is None:
        ensure_ledger(db, company_id, actor=actor, now=now)
        _refresh(db, co)
    return co


def mark_lead(db: Session, company_id: int, *, stage: str = "qualified", meeting_at: datetime | None = None,
              actor: Actor = TEAM, note: str | None = None, now: datetime | None = None) -> Company:
    """A PERSON decides: this company is a lead. Overrides everything (no contact / response preconditions); a closed
    company is reopened first. Clears the "suggested: Lead" hint."""
    stage = canonical_stage(stage) or stage
    if stage not in COMPANY_SUB_STATUSES["lead"]:
        raise invalid("stage_invalid", "Choose a valid lead status.")
    co = company_row(db, company_id)
    ensure_contactable(db, company_id=company_id)
    stamp = now_or(now)
    if co.stage == "client" and not co.off_ramp:
        raise DomainError("stage_invalid", "This company is already a customer.", 409)
    ld = open_lead_of(db, company_id)
    if ld is not None:
        leads.move_stage(db, ld.id, stage, meeting_at=meeting_at, actor=actor, now=stamp)
    else:
        last = _revivable_lead(db, company_id, co.off_ramp_at)  # SMA-166: read before the new lead exists / the reopen
        p = ensure_ledger(db, company_id, actor=actor, now=stamp)
        if p.status == "closed":
            prospects.reopen(db, p.id, actor=actor, now=stamp)
        if co.off_ramp in ("not_interested", *QUIET_OFF_RAMPS):
            co.off_ramp = None
        new = leads.convert(db, p.id, stage=stage, meeting_at=meeting_at, opened_by="manual", actor=actor, note=note, now=stamp,
                            require_contact=False)
        # SMA-166: the previous closed lead's follow-ups come back on the NEW lead (after lead_created cancelled the
        # prospect's), so the company page (which lists the open lead's) shows them
        if last is not None:
            followups.restore_cancelled(db, lead_id=last.id, reasons=followups.LEAD_CLOSE_REASONS, since=last.closed_at,
                                        move_to_lead_id=new.id, actor=actor, now=stamp)
    co.lead_suggestion = None
    _refresh(db, co)
    return co


def set_lead_status(db: Session, company_id: int, sub_status: str, *, actor: Actor = TEAM, proposal_sent_on: date | None = None,
                    meeting_at: datetime | None = None, value_estimate: int | None = None, outcome_note: str | None = None,
                    now: datetime | None = None) -> Company:
    sub_status = canonical_stage(sub_status) or sub_status
    if sub_status not in COMPANY_SUB_STATUSES["lead"]:
        raise invalid("stage_invalid", "Choose a valid lead status.")
    co = company_row(db, company_id)
    open_leads = open_leads_of(db, company_id)
    if not open_leads:
        raise DomainError("stage_invalid", "This company is not a lead.", 409)
    # SMA-236: a company can hold more than one open lead (one per merged prospect). The company shows the furthest
    # along, so a status change moves them all: moving only the newest left the card where it was.
    for ld in open_leads:
        leads.move_stage(db, ld.id, sub_status, proposal_sent_on=proposal_sent_on, meeting_at=meeting_at,
                         value_estimate=value_estimate, outcome_note=outcome_note, actor=actor, now=now)
    _refresh(db, co)
    return co


def mark_client(db: Session, company_id: int, *, actor: Actor = TEAM, note: str | None = None, now: datetime | None = None) -> Company:
    """A PERSON marks the company a client (directly, or because an enquiry was marked Won). Idempotent; a company that
    is already a client stays one (later enquiries are upsell)."""
    co = company_row(db, company_id)
    stamp = now_or(now)
    if co.off_ramp in COMPANY_ONLY_OFF_RAMPS:
        if co.off_ramp == "do_not_contact":
            ensure_contactable(db, company_id=company_id)
        co.off_ramp = None  # lost_client -> won back
    already = db.scalar(select(Client.id).where((Client.company_id == company_id) | Client.prospect_id.in_(
        select(Prospect.id).where(Prospect.company_id == company_id))).limit(1))
    if already is None:
        p = ensure_ledger(db, company_id, actor=actor, now=stamp)
        leads.promote_to_client(db, p.id, actor=actor, note=note or "Marked as customer", now=stamp)
    co.lead_suggestion = None
    _refresh(db, co)
    return co


def go_off_ramp(db: Session, company_id: int, off_ramp: str, *, reason: str | None = None, actor: Actor = TEAM,
                now: datetime | None = None) -> Company:
    """Close the company: not_interested | no_response | dormant | do_not_contact | lost_client. Remembers where it stood so a reopen
    restores it."""
    if off_ramp not in OFF_RAMPS:
        raise invalid("off_ramp_invalid", "Choose a valid way to close this company.")
    co = company_row(db, company_id)
    stamp = now_or(now)
    why = (reason or "").strip()[:200] or None
    if co.off_ramp == off_ramp:
        return co
    if off_ramp == "lost_client" and co.stage != "client":
        raise DomainError("off_ramp_invalid", "Only a customer can become a lost customer.", 409)
    if off_ramp in ("not_interested", *QUIET_OFF_RAMPS) and co.stage not in ("prospect", "lead"):
        raise DomainError("off_ramp_invalid", "A customer is closed as 'Lost customer'.", 409)
    if off_ramp in COMPANY_ONLY_OFF_RAMPS:
        was = (co.stage, co.sub_status, co.off_ramp)
        co.resume_stage, co.resume_sub_status = co.stage, co.sub_status
        co.off_ramp, co.off_ramp_reason, co.off_ramp_at, co.stage_changed_at, co.updated_at = off_ramp, why, stamp, stamp, stamp
        db.flush()
        for p in ledger_prospects(db, company_id):
            followups.cancel_open(db, prospect_id=p.id, reason=off_ramp, actor=actor, now=stamp)
        for ld in db.scalars(select(Lead).where(Lead.closed_at.is_(None), Lead.prospect_id.in_(select(Prospect.id).where(Prospect.company_id == company_id)))):
            followups.cancel_open(db, lead_id=ld.id, reason=off_ramp, actor=actor, now=stamp)
        timeline.add_event(
            db, subject_type="company", subject_id=company_id, kind="stage_change", company_id=company_id, actor=actor,
            body=f"Closed: {OFF_RAMP_LABELS[off_ramp]}" + (f" - {why}" if why else ""),
            data={"off_ramp": off_ramp, "from": {"stage": was[0], "sub_status": was[1], "off_ramp": was[2]}}, occurred_at=stamp,
        )
    else:
        ld = open_lead_of(db, company_id)
        reason_code = off_ramp  # not_interested | no_response | dormant (SMA-281)
        if ld is not None:
            quiet = off_ramp != "not_interested"
            leads.move_stage(db, ld.id, "no_response" if quiet else "lost",
                             outcome_note=why or (QUIET_NOTES[off_ramp] if quiet else None), actor=actor, now=stamp)
            ld.close_reason = off_ramp if quiet else None
            db.flush()
        else:
            open_ps = [p for p in ledger_prospects(db, company_id) if p.status == "open"]
            for p in open_ps:
                prospects.close(db, p.id, reason_code, actor=actor, now=stamp)
            if not open_ps and co.off_ramp in QUIET_OFF_RAMPS and off_ramp in QUIET_OFF_RAMPS:
                _requiet(db, company_id, off_ramp, why=why, actor=actor, now=stamp)
    _refresh(db, co)
    if why and co.off_ramp == off_ramp:
        co.off_ramp_reason = why
    return co


def _requiet(db: Session, company_id: int, off_ramp: str, *, why: str | None, actor: Actor, now: datetime) -> None:
    """SMA-281: a closed company switched between No response and Dormant: its latest closure says which."""
    pids = [p.id for p in ledger_prospects(db, company_id)]
    ld = db.scalar(select(Lead).where(Lead.closed_at.is_not(None), Lead.stage == "no_response",
                                      (Lead.company_id == company_id) | Lead.prospect_id.in_(pids)).order_by(Lead.closed_at.desc()).limit(1))
    p = db.scalar(select(Prospect).where(Prospect.id.in_(pids), Prospect.status == "closed").order_by(Prospect.closed_at.desc()).limit(1))
    if ld is not None and (p is None or (p.closed_at or now) <= ld.closed_at):
        ld.close_reason = off_ramp
    elif p is not None:
        p.closed_reason = off_ramp
    else:
        return
    timeline.add_event(db, subject_type="company", subject_id=company_id, kind="stage_change", company_id=company_id, actor=actor,
                       body=f"Close reason changed to {OFF_RAMP_LABELS[off_ramp]}" + (f" - {why}" if why else ""), data={"close_reason": off_ramp},
                       occurred_at=now)
    db.flush()


def reopen(db: Session, company_id: int, *, actor: Actor = TEAM, is_admin: bool = False, now: datetime | None = None) -> Company:
    """Reopen (recover) a closed company: it returns to the pipeline and the stage it was closed from (SMA-193) - an
    enquiry company to the Enquiries board, an outreach one to the Prospects board, at the stage its prospect had; a
    company closed as a lead gets that lead back at the stage before Lost / No response; a lost client is won back as a
    client. Do not contact needs an admin."""
    co = company_row(db, company_id)
    stamp = now_or(now)
    off = co.off_ramp
    if off is None:
        return co
    if off == "do_not_contact" and not is_admin:
        raise DomainError("forbidden", "Only an admin can reopen a company marked Do not contact.", 403)
    if off in COMPANY_ONLY_OFF_RAMPS:
        closed_at = co.off_ramp_at  # SMA-166: the close stamp, read before it is cleared
        co.off_ramp, co.off_ramp_reason, co.off_ramp_at, co.updated_at = None, None, None, stamp
        db.flush()
        for p in ledger_prospects(db, company_id):
            followups.restore_cancelled(db, prospect_id=p.id, reasons=(off,), since=closed_at, actor=actor, now=stamp)
        for lead_id in db.scalars(select(Lead.id).where((Lead.company_id == company_id) | Lead.prospect_id.in_(
                select(Prospect.id).where(Prospect.company_id == company_id)))):
            followups.restore_cancelled(db, lead_id=lead_id, reasons=(off,), since=closed_at, actor=actor, now=stamp)
        timeline.add_event(db, subject_type="company", subject_id=company_id, kind="stage_change", company_id=company_id,
                           body=f"Reopened (was {OFF_RAMP_LABELS[off]})", data={"reopened": off}, actor=actor, occurred_at=stamp)
        company_projection.recompute(db.connection(), {company_id}, actor=actor.label, actor_member_id=actor.member_id)
        db.refresh(co)
        if off == "lost_client" or co.stage == "client":
            return co
    if _closed_as_lead(db, co):
        # SMA-166: a company closed while it was a lead restarts as a prospect (Prospects: New); its lead stays closed
        co.pipeline_path = "outreach"
        _restart_as_new(db, co, actor=actor, now=stamp)
        where = "back to Prospects as New"
    else:
        # SMA-193: a company closed as a prospect goes back where it was closed from - the same pipeline (an enquiry
        # company to the Enquiries board) and the stage its prospect had
        _restart_as_new(db, co, actor=actor, now=stamp, keep_stage=True)
        p = primary_prospect(db, co.id)
        board = "Enquiries" if (co.pipeline_path or "enquiry") == "enquiry" and _has_accepted_enquiry(db, co.id) else "Prospects"
        where = f"back to {board}: {stage_label(p.stage) if p else 'New'}"
    _refresh(db, co)
    if off not in COMPANY_ONLY_OFF_RAMPS:
        timeline.add_event(db, subject_type="company", subject_id=company_id, kind="stage_change", company_id=company_id,
                           body=f"Reopened (was {OFF_RAMP_LABELS.get(off, off)}): {where}",
                           data={"reopened": off}, actor=actor, occurred_at=stamp)
    return co


def _has_accepted_enquiry(db: Session, company_id: int) -> bool:
    from sales0.db.models import Enquiry

    return db.scalar(select(Enquiry.id).where(Enquiry.company_id == company_id, Enquiry.review_status == "accepted").limit(1)) is not None


def _closed_as_lead(db: Session, co: Company) -> bool:
    """The company was a lead when it was closed (its current close came from / with a lead's Lost or No response)."""
    if _revivable_lead(db, co.id, co.off_ramp_at) is not None:
        return True
    open_or_closed_prospects = [p for p in ledger_prospects(db, co.id) if p.status in ("open", "closed")]
    return not open_or_closed_prospects and _last_closed_lead(db, co.id) is not None


def _last_closed_lead(db: Session, company_id: int) -> Lead | None:
    """The company's most recently closed lead (SMA-166: whose cancelled follow-ups a restart / new lead brings back)."""
    return db.scalar(select(Lead).where(Lead.closed_at.is_not(None), (Lead.company_id == company_id) | Lead.prospect_id.in_(
        select(Prospect.id).where(Prospect.company_id == company_id))).order_by(Lead.closed_at.desc(), Lead.id.desc()).limit(1))


def _revivable_lead(db: Session, company_id: int, close_start: datetime | None) -> Lead | None:
    """SMA-166: the closed lead whose cancelled follow-ups may come back when the company's current close is undone -
    its most recently closed lead, Lost / No response, and closed as PART of that close (``closed_at`` at or after the
    close's start, the company's ``off_ramp_at``: a lead-stage company closed via its lead shares the lead's stamp, a
    company-level close stamps the same action time). A lead closed before (the company was worked again since) or a
    company with no current close brings nothing back."""
    if close_start is None:
        return None
    last = _last_closed_lead(db, company_id)
    if last is None or last.stage not in ("lost", "no_response") or last.closed_at is None or last.closed_at < close_start:
        return None
    return last


def _restart_as_new(db: Session, co: Company, *, actor: Actor, now: datetime, keep_stage: bool = False) -> None:
    """Make the company an open prospect at New: reopen its latest closed prospect row (back to New), or start a fresh
    prospect row when the earlier one became a lead (that lead stays closed in the history)."""
    rows = ledger_prospects(db, co.id)
    live = [p for p in rows if p.status == "open"]
    if not live and db.scalar(select(Lead.id).where(Lead.closed_at.is_(None), (Lead.company_id == co.id) | Lead.prospect_id.in_(
            select(Prospect.id).where(Prospect.company_id == co.id))).limit(1)) is not None:
        return  # an open lead (should not happen for a closed company): leave it on the Leads board
    if live:
        target = max(live, key=lambda p: p.id)
    else:
        closed = [p for p in rows if p.status == "closed"]
        # SMA-166: its follow-ups come back on the prospect row the company restarts on (only when its close is part of
        # the close being undone; ``off_ramp_at`` is still set here: reopen() clears it only for company-only off-ramps,
        # and then recomputes it from the ledger)
        last = _revivable_lead(db, co.id, co.off_ramp_at)
        if closed:
            target = max(closed, key=lambda r: (r.closed_at or r.updated_at, r.id))
            prospects.reopen(db, target.id, actor=actor, now=now)
            if last is not None:
                followups.restore_cancelled(db, lead_id=last.id, reasons=followups.LEAD_CLOSE_REASONS, since=last.closed_at,
                                            move_to_prospect_id=target.id, actor=actor, now=now)
        else:
            prev = rows[-1] if rows else None
            target = Prospect(
                kind=prev.kind if prev else "company_enquiry", name=(prev.name if prev else co.name)[:200], company_id=co.id,
                contact_id=prev.contact_id if prev else None, stage="new", stage_source="app", status="open", source="manual",
                priority=prev.priority if prev else None, actor=actor.label[:80], actor_member_id=actor.member_id,
                created_at=now, updated_at=now,
            )
            db.add(target)
            db.flush()
            timeline.add_event(db, subject_type="prospect", subject_id=target.id, kind="created", company_id=co.id,
                               body="Reopened: a new prospect cycle starts at New.", data={"source": "reopen"}, actor=actor,
                               occurred_at=now, prospect_id=target.id)
            # SMA-166: the follow-ups the lead's close cancelled come back on the new prospect (the lead stays closed)
            if last is not None:
                followups.restore_cancelled(db, lead_id=last.id, reasons=followups.LEAD_CLOSE_REASONS, since=last.closed_at,
                                            move_to_prospect_id=target.id, actor=actor, now=now)
    if target.stage != "new" and not keep_stage:  # SMA-193: a recovered prospect keeps the stage it was closed from
        prospects.move_stage(db, target.id, "new", actor=actor, note="Reopened", now=now)


# ---------------------------------------------------------------------------- one manual move (drag / "..." menu)
MOVE_TARGETS: tuple[str, ...] = (
    *(f"prospect:{s}" for s in PROSPECT_STAGES), *(f"lead:{s}" for s in COMPANY_SUB_STATUSES["lead"]), "client",
    *(f"closed:{o}" for o in OFF_RAMPS),
)


def move_label(target: str) -> str:
    kind, _, sub = target.partition(":")
    if kind == "closed":
        return f"Closed: {OFF_RAMP_LABELS.get(sub, sub)}"
    if kind == "client":
        return "Customer"
    return f"{stage_label(kind)}: {sub_label(sub)}"


def move_to(db: Session, company_id: int, target: str, *, actor: Actor = TEAM, why: str | None = None,
            meeting_at: datetime | None = None, is_admin: bool = False, now: datetime | None = None) -> Company:
    """A PERSON sets the company's status (a board drag, a card's Move... button or the "..." menu): any board column,
    Client, or a close reason. The only way a company changes board: nothing moves one automatically. A company marked
    Client by mistake can be moved back to any Leads or Prospects status (``undo_client``)."""
    kind0, sep, sub0 = target.partition(":")
    if kind0 in ("lead", "prospect") and sep:
        target = f"{kind0}:{canonical_stage(sub0)}"  # SMA-17: a stale page may still post a retired stage
    if target not in MOVE_TARGETS:
        raise invalid("stage_invalid", "Choose a valid status.")
    co = company_row(db, company_id)
    stamp = now_or(now)
    note = (why or "").strip()[:300] or None
    kind, _, sub = target.partition(":")
    if kind == "closed":
        return go_off_ramp(db, company_id, sub, reason=note, actor=actor, now=stamp)
    if co.stage == "client" and kind in ("lead", "prospect"):
        undo_client(db, company_id, target, actor=actor, why=note, meeting_at=meeting_at, now=stamp)
        _refresh(db, co)
        return co
    if co.off_ramp:
        if kind == "prospect" or co.off_ramp in COMPANY_ONLY_OFF_RAMPS:
            reopen(db, company_id, actor=actor, is_admin=is_admin, now=stamp)
            _refresh(db, co)
    if kind == "client":
        mark_client(db, company_id, actor=actor, note=note, now=stamp)
    elif kind == "lead":
        if co.stage == "lead" and not co.off_ramp:
            set_lead_status(db, company_id, sub, actor=actor, meeting_at=meeting_at, outcome_note=None, now=stamp)
            if note:
                timeline.add_event(db, subject_type="company", subject_id=company_id, kind="note", company_id=company_id,
                                   body=f"Moved to {sub_label(sub)}: {note}", actor=actor, occurred_at=stamp)
        else:
            mark_lead(db, company_id, stage=sub, meeting_at=meeting_at, actor=actor, note=note, now=stamp)
    else:
        if co.stage in ("lead", "client") and not co.off_ramp:
            raise DomainError("stage_invalid", f"This company is a {stage_label(co.stage).lower()} - it cannot go back to the "
                              "Prospects board. Close it instead (it can be reopened as a new prospect).", 409)
        if co.stage is None:
            ensure_ledger(db, company_id, actor=actor, now=stamp)
            _refresh(db, co)
        if sub == "new":  # SMA-33: a person putting it at Prospect: New means outreach (the Prospects board)
            co.pipeline_path = "outreach"
        set_prospect_status(db, company_id, sub, actor=actor, note=note, now=stamp)
    _refresh(db, co)
    return co


def undo_client(db: Session, company_id: int, target: str, *, actor: Actor = TEAM, why: str | None = None,
                meeting_at: datetime | None = None, now: datetime | None = None) -> Company:
    """A company was marked Client BY MISTAKE: put it back as if it never was one, at ``target`` (``lead:<stage>`` or
    ``prospect:<stage>``). The client record is removed (its people and characteristics move back to the prospect), the
    won lead is reopened at the chosen lead stage (or removed for a Prospects status, when it only existed to make the
    client), enquiries marked Won go back to the chosen status, and the timeline says what was undone."""
    from sales0.db.models import ContactLink, Enquiry, EntityCharacteristic
    from sales0.db.models.enums_crm import ENQUIRY_DEAL_STATUSES

    kind, _, sub = target.partition(":")
    if kind not in ("lead", "prospect") or sub not in COMPANY_SUB_STATUSES[kind]:
        raise invalid("stage_invalid", "Choose a Leads or Prospects status.")
    co = company_row(db, company_id)
    stamp = now_or(now)
    pids = select(Prospect.id).where(Prospect.company_id == company_id)
    clients = list(db.scalars(select(Client).where((Client.company_id == company_id) | Client.prospect_id.in_(pids))))
    won = list(db.scalars(select(Lead).where(Lead.stage == "won", (Lead.company_id == company_id) | Lead.prospect_id.in_(pids))
                         .order_by(Lead.id.desc())))
    if not clients and not won:
        raise DomainError("stage_invalid", "This company is not a customer.", 409)
    p = primary_prospect(db, company_id) or ensure_ledger(db, company_id, actor=actor, now=stamp)
    for c in clients:  # what hung off the client goes back to the prospect, then the client row goes
        for ec in db.scalars(select(EntityCharacteristic).where(EntityCharacteristic.entity_type == "client", EntityCharacteristic.entity_id == c.id)):
            dup = db.scalar(select(EntityCharacteristic.id).where(EntityCharacteristic.characteristic_id == ec.characteristic_id,
                                                                  EntityCharacteristic.entity_type == "prospect", EntityCharacteristic.entity_id == p.id))
            if dup is None:
                ec.entity_type, ec.entity_id = "prospect", p.id
            else:
                db.delete(ec)
        for cl in db.scalars(select(ContactLink).where(ContactLink.entity_type == "client", ContactLink.entity_id == c.id)):
            db.delete(cl)
        db.delete(c)
    db.flush()
    keep = won[0] if won else None
    for ld in won[1:]:  # older won leads of the same company: close them as no response (history kept)
        ld.stage, ld.updated_at = "no_response", stamp
    if co.off_ramp == "lost_client":
        co.off_ramp, co.off_ramp_reason, co.off_ramp_at = None, None, None
    if kind == "lead":
        if keep is None:
            if p.status == "closed":
                prospects.reopen(db, p.id, actor=actor, now=stamp)
            leads.convert(db, p.id, stage=sub, meeting_at=meeting_at, opened_by="manual", actor=actor, now=stamp, require_contact=False)
        else:
            keep.stage, keep.closed_at, keep.updated_at = sub, None, stamp
            if meeting_at is not None:
                keep.meeting_at = meeting_at
    else:
        if keep is not None:
            db.delete(keep)  # the lead only stood for the (mistaken) win
        db.flush()
        if p.status != "open":
            p.status, p.closed_reason, p.closed_at = "open", None, None
        p.stage, p.stage_source, p.updated_at = sub, "app", stamp
    db.flush()
    deal = sub if sub in ENQUIRY_DEAL_STATUSES else ("open" if sub == "new" else None)
    if deal:
        for e in db.scalars(select(Enquiry).where(Enquiry.company_id == company_id, Enquiry.deal_status == "won")):
            e.deal_status, e.deal_status_source = deal, "app"
    timeline.add_event(
        db, subject_type="company", subject_id=company_id, kind="stage_change", company_id=company_id, actor=actor,
        body=f"Customer status undone (marked by mistake): now {move_label(target)}" + (f" - {why}" if why else ""),
        data={"undo_client": True, "to": target, "clients_removed": len(clients)}, occurred_at=stamp,
    )
    company_projection.recompute(db.connection(), {company_id}, actor=actor.label, actor_member_id=actor.member_id)
    _refresh(db, co)
    return co


# ---------------------------------------------------------------------------- suggest Lead
def suggest_lead(db: Session, company_id: int, kind: str, detail: str, *, now: datetime | None = None) -> bool:
    """Show a "suggested: Lead" hint on a prospect company (from a reply classification, a meeting / proposal date, an
    enquiry marked Meeting scheduled / Proposal sent). NEVER moves the stage. A dismissed hint of the same kind and
    detail is not raised again. Returns whether the hint was set."""
    co = db.get(Company, company_id)
    allowed = ("prospect", "lead") if kind == "client" else ("prospect",)
    if co is None or co.stage not in allowed or co.off_ramp in COMPANY_ONLY_OFF_RAMPS:
        return False
    cur = co.lead_suggestion or {}
    if cur and cur.get("kind") == kind and cur.get("detail") == detail:
        return False
    stamp = now_or(now)
    co.lead_suggestion = {"kind": kind, "detail": detail[:200], "at": stamp.astimezone(UTC).isoformat(), "dismissed_at": None}
    db.flush()
    return True


def active_suggestion(co: Company) -> dict[str, Any] | None:
    s = co.lead_suggestion
    if not s or s.get("dismissed_at"):
        return None
    if co.stage != "prospect" and not (s.get("kind") == "client" and co.stage == "lead"):
        return None
    return s


def suggest_client(db: Session, company_id: int, detail: str, *, now: datetime | None = None) -> bool:
    """Show a "suggested: Client" hint (an enquiry was marked Won). NEVER moves the company: a person decides."""
    return suggest_lead(db, company_id, "client", detail, now=now)


def dismiss_suggestion(db: Session, company_id: int, *, actor: Actor = TEAM, now: datetime | None = None) -> Company:
    co = company_row(db, company_id)
    s = dict(co.lead_suggestion or {})
    if s and not s.get("dismissed_at"):
        s["dismissed_at"] = now_or(now).astimezone(UTC).isoformat()
        co.lead_suggestion = s
        db.flush()
    return co


def accept_suggestion(db: Session, company_id: int, *, actor: Actor = TEAM, now: datetime | None = None) -> Company:
    co = company_row(db, company_id)
    if (co.lead_suggestion or {}).get("kind") == "client":
        return mark_client(db, company_id, actor=actor, note="Accepted the suggestion (an enquiry was marked Won)", now=now)
    return mark_lead(db, company_id, actor=actor, note="Accepted the suggestion", now=now)


# ---------------------------------------------------------------------------- read model for the company page
class LifeView(BaseModel):
    company_id: int
    name: str
    website: str | None = None
    linkedin_url: str | None = None
    city: str | None = None
    stage: str | None = None
    stage_label: str
    sub_status: str | None = None
    sub_label: str | None = None
    sub_options: list[tuple[str, str]] = Field(default_factory=list)
    off_ramp: str | None = None
    off_ramp_label: str | None = None
    off_ramp_reason: str | None = None
    off_ramp_options: list[tuple[str, str]] = Field(default_factory=list)
    resume_label: str | None = None
    suggestion: dict[str, Any] | None = None
    owner_member_id: int | None = None
    owner_name: str | None = None
    open_lead_id: int | None = None
    lead_proposal_sent_on: date | None = None
    lead_meeting_at: datetime | None = None
    lead_value_estimate: int | None = None
    lead_outcome_note: str | None = None
    client_since: date | None = None
    primary_prospect_id: int | None = None
    ledger_count: int = 0
    status_help: str | None = None  # what moves the current status
    move_groups: list[tuple[str, list[tuple[str, str, str]]]] = Field(default_factory=list)  # (group, [(target, label, help)])


def life_view(db: Session, company_id: int) -> LifeView:
    from sales0.db.models import TeamMember

    co = company_row(db, company_id)
    stage = co.stage
    if stage == "prospect":
        subs = [(s, SUB_LABELS[s]) for s in COMPANY_SUB_STATUSES["prospect"]]
    elif stage == "lead":
        subs = [(s, SUB_LABELS[s]) for s in COMPANY_SUB_STATUSES["lead"]]
    else:
        subs = []
    ld = open_lead_of(db, company_id)
    client = db.scalar(select(Client).where((Client.company_id == company_id) | Client.prospect_id.in_(
        select(Prospect.id).where(Prospect.company_id == company_id))).order_by(Client.id).limit(1))
    p = primary_prospect(db, company_id)
    owner = db.get(TeamMember, co.owner_member_id) if co.owner_member_id else None
    from sales0.services.crm.status_help import STATUS_HELP

    resume = None
    if co.off_ramp and co.off_ramp != "lost_client":
        resume = "Prospects / New"
    return LifeView(
        company_id=co.id, name=co.name, website=co.website, linkedin_url=co.linkedin_url, city=co.city, stage=stage,
        stage_label=stage_label(stage), sub_status=co.sub_status, sub_label=sub_label(co.sub_status) if co.sub_status else None,
        sub_options=subs, off_ramp=co.off_ramp, off_ramp_label=OFF_RAMP_LABELS.get(co.off_ramp or ""),
        off_ramp_reason=co.off_ramp_reason,
        off_ramp_options=[(k, OFF_RAMP_LABELS[k]) for k in OFF_RAMPS_BY_STAGE.get(stage or "", ("do_not_contact",))],
        resume_label=resume, suggestion=active_suggestion(co), owner_member_id=co.owner_member_id,
        owner_name=owner.name if owner else None, open_lead_id=ld.id if ld else None,
        lead_proposal_sent_on=ld.proposal_sent_on if ld else None, lead_meeting_at=ld.meeting_at if ld else None,
        lead_value_estimate=ld.value_estimate if ld else None, lead_outcome_note=ld.outcome_note if ld else None,
        client_since=client.started_on if client else None, primary_prospect_id=p.id if p else None,
        ledger_count=len(ledger_prospects(db, company_id)),
        status_help=STATUS_HELP.get(co.sub_status or "") if co.stage and not co.off_ramp else None,
        move_groups=move_groups(co),
    )


CLOSE_HELP = {
    "not_interested": "Closed: they said no (a lead becomes Lost). It leaves every board; reopen it later from Companies -> Archived.",
    "no_response": "Closed: we reached out and followed up, they never replied. Follow-ups are cancelled; reopen it later.",
    "dormant": "Closed: they replied or showed interest earlier, then went quiet. Follow-ups are cancelled; reopen it later.",
    "do_not_contact": "Closed: never contact again - nothing can be drafted or sent. Only an admin can reopen it.",
    "lost_client": "Closed: a customer that left us. Winning them back makes them a customer again.",
}


def move_groups(co: Company) -> list[tuple[str, list[tuple[str, str, str]]]]:
    """The statuses a person may pick by hand for this company (the "..." menu and the board drag), with what each means."""
    from sales0.services.crm.status_help import STATUS_HELP

    out: list[tuple[str, list[tuple[str, str, str]]]] = []
    back = co.stage == "client" and not co.off_ramp  # marked client by mistake: back to any Leads / Prospects status
    if co.stage in (None, "prospect") or co.off_ramp or back:
        out.append(("Prospects" + (" (undo customer)" if back else ""),
                    [(f"prospect:{s}", SUB_LABELS[s], STATUS_HELP[s]) for s in PROSPECT_STAGES]))
    out.append(("Leads" + (" (undo customer)" if back else ""),
                [(f"lead:{s}", SUB_LABELS[s], STATUS_HELP[s]) for s in COMPANY_SUB_STATUSES["lead"]]))
    out.append(("Customer", [("client", "Customer", STATUS_HELP["active"])]))
    if not co.off_ramp and co.stage:
        out.append(("Close", [(f"closed:{k}", OFF_RAMP_LABELS[k], CLOSE_HELP[k]) for k in OFF_RAMPS_BY_STAGE.get(co.stage, ("do_not_contact",))]))
    return out


# ---------------------------------------------------------------------------- people of the company
def _role_text(role: str | None) -> str | None:
    text = " ".join((role or "").split())[:40]
    return text or None


def add_person(db: Session, company_id: int, *, full_name: str | None = None, email: str | None = None, phone: str | None = None,
               title: str | None = None, linkedin_url: str | None = None, role: str | None = None, actor: Actor = TEAM,
               now: datetime | None = None, location: str | None = None):  # type: ignore[no-untyped-def]
    """Add (or match) a PERSON and link them to the company with a role (decision maker, HR / L&D, influencer, other -
    free text allowed). A person can belong to several companies; the link is per company."""
    company_row(db, company_id)
    p = primary_prospect(db, company_id)
    if p is not None:
        view = prospects.add_contact(db, p.id, full_name=full_name, email=email, phone=phone, title=title,
                                     linkedin_url=linkedin_url, actor=actor, now=now, location=location)
    else:
        from sales0.services.crm import contacts as contacts_mod

        row, _ = contacts_mod.upsert_row(db, full_name=full_name, email=email, phone=phone, title=title,
                                         linkedin_url=linkedin_url, company_id=company_id, origin="manual", actor=actor, now=now,
                                         location=location)
        view = contacts_mod.views_for(db, [row])[0]
    from sales0.services.crm import contacts as contacts_mod

    contacts_mod.link(db, view.id, "company", company_id, _role_text(role))
    return view


def set_person_role(db: Session, company_id: int, contact_id: int, role: str | None) -> None:
    """The person's role at THIS company (free text; the usual ones are in ``PERSON_ROLE_LABELS``)."""
    from sales0.db.models import ContactLink
    from sales0.services.crm import contacts as contacts_mod

    company_row(db, company_id)
    contacts_mod.link(db, contact_id, "company", company_id, None)
    row = db.scalar(select(ContactLink).where(ContactLink.contact_id == contact_id, ContactLink.entity_type == "company",
                                              ContactLink.entity_id == company_id))
    assert row is not None
    row.role = _role_text(role)
    db.flush()


def person_roles(db: Session, company_id: int) -> dict[int, str]:
    """contact id -> role at the company (the company link first, else the role on a prospect link, e.g. buyer)."""
    from sales0.db.models import ContactLink

    out: dict[int, str] = {}
    pids = [p.id for p in ledger_prospects(db, company_id)]
    for ctype, ids in (("prospect", pids), ("company", [company_id])):
        if not ids:
            continue
        for cid, role in db.execute(select(ContactLink.contact_id, ContactLink.role).where(
                ContactLink.entity_type == ctype, ContactLink.entity_id.in_(ids), ContactLink.role.is_not(None))).all():
            out[cid] = role
    return out


def set_owner(db: Session, company_id: int, member_id: int | None, *, actor: Actor = TEAM, now: datetime | None = None) -> Company:
    from sales0.services.activity import member_log

    co = company_row(db, company_id)
    before = co.owner_member_id
    co.owner_member_id = member_id
    db.flush()
    # SMA-265: the permanent record (the owner column itself is overwritten)
    member_log.record_assignment(db, subject="company", company_id=company_id, from_member_id=before, to_member_id=member_id,
                                 actor=actor, now=now)
    return co


__all__ = [
    "COMPANY_STAGES", "OFF_RAMP_LABELS", "SUB_LABELS", "SYSTEM", "accept_suggestion", "active_suggestion", "add_to_pipeline",
    "dismiss_suggestion", "ensure_contactable", "ensure_ledger", "go_off_ramp", "mark_client", "mark_lead", "primary_prospect",
    "MOVE_TARGETS", "move_label", "move_to", "undo_client", "reopen", "set_lead_status", "set_prospect_status", "suggest_lead",
]
