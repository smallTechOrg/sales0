"""SMA-203: the company page's follow-up section - + New follow-up, Next up, History - and its actions.

Every action answers htmx with the section re-rendered in place (plus a toast); a plain form gets a redirect back to the
company page; JSON callers get ``{ok: true}``.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.db.engine import get_db
from sales0.db.models import FollowUp, Prospect, TeamMember
from sales0.errors import DomainError
from sales0.services.crm import followup_flow as flow
from sales0.services.crm import followup_log
from sales0.web.acting import get_acting_member_optional
from sales0.web.context import actor_of, crm_done, crm_guard, is_htmx, parse_date
from sales0.web.envelope import wants_json
from sales0.web.envelope import ok as envelope_ok

router = APIRouter()


def _company_of(db: Session, t: flow.Target) -> int | None:
    return db.scalar(select(Prospect.company_id).where(Prospect.id == t.prospect_id))


def section_ctx(db: Session, t: flow.Target, member: TeamMember | None, *, can_act: bool = True) -> dict[str, Any]:
    """What ``pipeline/_followups.html`` needs (as ``fs``)."""
    from sales0.services.team import members as members_service

    sec = flow.section(db, t)
    people = followup_log.people_for(db, t.prospect_id)
    last_person, last_media, per_person = flow.last_mediums(sec.entries)
    today = flow._today()  # noqa: SLF001
    team = [(m.id, m.name) for m in members_service.list_members(db, include_inactive=False)]
    me = member.id if member is not None else None
    key = f"lead/{t.lead_id}" if t.lead_id else f"prospect/{t.prospect_id}"
    return {"fs": {
        "rows": sec.rows, "groups": [("overdue", "Overdue", sec.group("overdue")), ("today", "Today", sec.group("today")),
                                     ("later", "Later", sec.group("later"))],
        "entries": sec.entries, "shown": flow.HISTORY_SHOWN, "people": people, "team": team, "me": me, "today": today,
        "next_default": flow.working_days_ahead(today), "mediums": [(m, flow.MEDIUM_LABELS[m]) for m in flow.MEDIUMS],
        "new_url": f"/followups/{key}/new", "can_act": can_act, "nobody": flow.NOBODY,
        "last_person": last_person, "last_media": last_media, "per_person_json": json.dumps(per_person),
        "entry_people": sorted({e.person for e in sec.entries if e.person}),
        "entry_media": [(m, flow.MEDIUM_LABELS[m]) for m in flow.MEDIUMS if any(m in e.mediums for e in sec.entries)],
        "company_id": _company_of(db, t),
        "no_follow_up": _no_follow_up(db, t),
        "drafts": _drafts(db, sec.rows, member),
    }}


def _drafts(db: Session, rows: list[Any], member: TeamMember | None) -> dict[int, dict[str, Any]]:
    """Per open follow-up: an AI email draft that exists (to review) or can be written now (only email ones)."""
    from sales0.services import followup_drafts
    from sales0.services.crm import followups

    fus = [f for f in (db.get(FollowUp, r.id) for r in rows) if f is not None and f.prospect_id is not None]
    ok = followup_drafts.explain(db, fus, member)
    pending = {v.id: v for v in followups.views_for(db, fus)} if fus else {}
    out: dict[int, dict[str, Any]] = {}
    for f in fus:
        v = pending.get(f.id)
        if v is not None and v.draft_message_id and v.draft_state in ("draft", "edited", "approved", "failed", "sending"):
            out[f.id] = {"message_id": v.draft_message_id}
        elif ok.get(f.id) is not None and ok[f.id].ok:
            out[f.id] = {"can_draft": True}
    return out


def _no_follow_up(db: Session, t: flow.Target) -> bool:
    from sales0.db.models import Flag

    return db.scalar(select(Flag.id).where(Flag.entity_type == "prospect", Flag.entity_id == t.prospect_id, Flag.kind == "no_follow_up",
                                           Flag.cleared_at.is_(None)).limit(1)) is not None


def summary_ctx(db: Session, company_id: int | None, contacted_at: Any = None) -> dict[str, Any]:
    """SMA-207: the company header's one-line summary (medium, last contacted, next follow-up)."""
    t = target_for_company(db, company_id)[0] if company_id else None
    return {"co_summary": flow.summary(db, t, contacted_at=contacted_at)}


def target_for_company(db: Session, company_id: int) -> tuple[flow.Target | None, bool]:
    """The company's follow-up target (its open lead, else its primary prospect) and whether it can be acted on."""
    from sales0.services.crm import lifecycle

    life = lifecycle.life_view(db, company_id)
    if life.open_lead_id:
        return flow.target_of(db, lead_id=life.open_lead_id), True
    if life.primary_prospect_id:
        p = db.get(Prospect, life.primary_prospect_id)
        ok = p is not None and p.status == "open" and not life.off_ramp and life.stage == "prospect"
        return flow.Target(life.primary_prospect_id), ok
    return None, False


def _respond(request: Request, db: Session, t: flow.Target, member: TeamMember | None, message: str) -> Response:
    if wants_json(request):
        return envelope_ok({"message": message})
    cid = _company_of(db, t)
    back = f"/companies/{cid}#follow-ups" if cid else "/pipeline"
    if not is_htmx(request):
        return crm_done(request, back, message)
    from sales0.web.routes import pipeline as pl

    can_act = True
    if cid:
        _t, can_act = target_for_company(db, cid)
    return pl._fragments(request, [("pipeline/_followups.html", section_ctx(db, t, member, can_act=can_act))], message)  # noqa: SLF001


def _target_of_path(db: Session, kind: str, ident: int) -> flow.Target:
    if kind == "lead":
        return flow.target_of(db, lead_id=ident)
    if kind == "prospect":
        return flow.target_of(db, prospect_id=ident)
    raise DomainError("not_found", "Not found.", 404)


def _target_of_fu(db: Session, follow_up_id: int) -> flow.Target:
    f = db.get(FollowUp, follow_up_id)
    if f is None:
        raise DomainError("not_found", "That follow-up no longer exists - refresh the page.", 404)
    if f.lead_id is not None:
        return flow.target_of(db, lead_id=f.lead_id)
    return flow.Target(f.prospect_id)  # type: ignore[arg-type]


def _int(value: str) -> int | None:
    try:
        return int(value) if value.strip() else None
    except ValueError:
        return None


def _on(value: str) -> bool:
    return value.strip().lower() in ("1", "on", "true", "yes")


def _back_of(db: Session, t: flow.Target | None) -> str:
    cid = _company_of(db, t) if t else None
    return f"/companies/{cid}" if cid else "/pipeline"


@router.post("/followups/{kind}/{ident}/new", response_model=None)
def new_followup(
    request: Request, kind: str, ident: int, note: str = Form(""), contact: str = Form(""), happened_on: str = Form(""),
    mediums: list[str] = Form(default_factory=list), other: str = Form(""), next_on: str = Form(""), next_text: str = Form(""),
    next_when: str = Form(""), next_date: str = Form(""), for_member: str = Form(""), reviewer: str = Form(""),
    db: Session = Depends(get_db), member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    """+ New follow-up: What happened (a log) and/or the Next follow-up, one Save."""
    t = _target_of_path(db, kind, ident)

    def run() -> Response:
        due = parse_date(next_date if next_when == "pick" else (next_when or next_date), label="next follow-up date")
        log, nxt = flow.save_new(
            db, t, actor=actor_of(member), note=note, contact=contact, happened_on=parse_date(happened_on, label="date it happened"),
            mediums=mediums, other=other, plan_next=_on(next_on), next_text=next_text, next_on=due,
            for_member=_int(for_member), reviewer=_int(reviewer),
        )  # fmt: skip
        parts = []
        if log is not None:
            parts.append(f"logged ({', '.join(flow.MEDIUM_LABELS.get(m, m) for m in (log.mediums or '').split(',') if m)})")
        if nxt is not None:
            parts.append(f"next follow-up {nxt.due_on:%d %b}" + (" (sent for review first)" if nxt.review_status == "requested" else ""))
        return _respond(request, db, t, member, ("Saved: " + " and ".join(parts) + ".").replace("Saved: l", "Saved: L"))

    return crm_guard(request, _back_of(db, t), run, db)


@router.post("/followups/{follow_up_id}/complete", response_model=None)
def complete_followup(
    request: Request, follow_up_id: int, note: str = Form(""), contact: str = Form(""), mediums: list[str] = Form(default_factory=list),
    other: str = Form(""), next_on: str = Form(""), next_text: str = Form(""), next_date: str = Form(""), for_member: str = Form(""),
    db: Session = Depends(get_db), member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    """Done on a row: a note (required) is logged against it, and it moves to History."""
    t = _target_of_fu(db, follow_up_id)

    def run() -> Response:
        _log, nxt = flow.mark_done(db, follow_up_id, actor=actor_of(member), note=note, contact=contact, mediums=mediums, other=other,
                                   plan_next=_on(next_on), next_text=next_text, next_on=parse_date(next_date, label="next follow-up date"),
                                   for_member=_int(for_member))
        return _respond(request, db, t, member, "Marked done" + (f"; next follow-up {nxt.due_on:%d %b}" if nxt else "") + ".")

    return crm_guard(request, _back_of(db, t), run, db)


@router.post("/followups/{follow_up_id}/send-review", response_model=None)
def send_review(request: Request, follow_up_id: int, reviewer: str = Form(""), db: Session = Depends(get_db),
                member: TeamMember | None = Depends(get_acting_member_optional)) -> Response:
    t = _target_of_fu(db, follow_up_id)

    def run() -> Response:
        f = flow.send_for_review(db, follow_up_id, _int(reviewer), actor=actor_of(member))
        name = db.get(TeamMember, f.reviewer_member_id).name  # type: ignore[union-attr]
        return _respond(request, db, t, member, f"Sent to {name} for review.")

    return crm_guard(request, _back_of(db, t), run, db)


@router.post("/followups/{follow_up_id}/add-review", response_model=None)
def add_review(request: Request, follow_up_id: int, notes: str = Form(""), db: Session = Depends(get_db),
               member: TeamMember | None = Depends(get_acting_member_optional)) -> Response:
    t = _target_of_fu(db, follow_up_id)

    def run() -> Response:
        f = flow.add_review(db, follow_up_id, notes, actor=actor_of(member))
        owner = db.get(TeamMember, f.assignee_member_id) if f.assignee_member_id else None
        return _respond(request, db, t, member, f"Review sent back{f' to {owner.name}' if owner else ''}.")

    return crm_guard(request, _back_of(db, t), run, db)


@router.post("/followups/{follow_up_id}/edit", response_model=None)
def edit_followup(request: Request, follow_up_id: int, assignee: str = Form(""), due_on: str = Form(""),
                  db: Session = Depends(get_db), member: TeamMember | None = Depends(get_acting_member_optional)) -> Response:
    t = _target_of_fu(db, follow_up_id)

    def run() -> Response:
        flow.edit(db, follow_up_id, assignee=_int(assignee), due_on=parse_date(due_on, label="date"), actor=actor_of(member))
        return _respond(request, db, t, member, "Follow-up saved.")

    return crm_guard(request, _back_of(db, t), run, db)


@router.post("/followups/{follow_up_id}/remove", response_model=None)
def remove_followup(request: Request, follow_up_id: int, db: Session = Depends(get_db),
                    member: TeamMember | None = Depends(get_acting_member_optional)) -> Response:
    t = _target_of_fu(db, follow_up_id)

    def run() -> Response:
        flow.remove(db, follow_up_id, actor=actor_of(member))
        return _respond(request, db, t, member, "Follow-up removed.")

    return crm_guard(request, _back_of(db, t), run, db)


__all__ = ["router", "section_ctx", "target_for_company"]
