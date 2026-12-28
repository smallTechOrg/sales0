"""The MCP WRITE tools (SMA-105): small, confirmed changes Zer0 makes on a person's behalf.

Each tool calls the SAME service the web UI's form calls (``crm.lifecycle.move_to``, ``crm.timeline.add_note``,
``crm.followup_log.add_note``, ``crm.followups.add_custom`` / ``snooze`` / ``complete``, ``followup_drafts`` /
``outreach.drafting``), so validation, timeline entries and side effects match a click in the app. Rules:

* No ``readOnlyHint``: Zer0 shows the person a Confirm / Cancel card and calls only after Confirm.
* The route (``web/routes/mcp.py``) requires the Zer0 role ``editor``+ and resolves the asker to their sales0 team member
  (``team.zer0_login.existing_member_for_identity``); every change is attributed to that member.
* E-mail: ``draft_outreach_email`` only ever creates a DRAFT in the outbox. Approving and sending stay in the app.
* Cheap idempotency: repeating a call that already took effect is a no-op success (``changed: false``), e.g. moving a
  company to the stage it is at, completing a done follow-up, the same note / touch / follow-up again within 10 minutes.
* Every result says what changed and links into the app (``url``, when ``SALES0_PUBLIC_URL`` is set).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from sales0.clock import local_today, utcnow
from sales0.config import get_settings
from sales0.db.models import Company, Contact, FollowUp, FollowUpNote, OutreachMessage, Prospect, TeamMember, TimelineEvent
from sales0.db.models.enums_crm import canonical_stage
from sales0.llm import LLMError
from sales0.services.crm import followup_log, followups, lifecycle, timeline
from sales0.services.crm.actor import Actor
from sales0.services.crm.views import FollowUpView
from sales0.mcp.tools import Tool, ToolError, _company_path, _day, _find_company, _follow_up, _linked, _opt_str, _owner, _url

DEDUPE_WINDOW = timedelta(minutes=10)
NOTE_MAX = 4000  # crm.timeline.add_note's limit
TOUCH_MAX = followup_log.MAX_TEXT
FOLLOW_UP_NOTE_MAX = 300
PENDING_DRAFT_STATES = ("draft", "edited", "approved")


# ---------------------------------------------------------------------- arguments
def _id(args: dict[str, Any], key: str) -> int | None:
    raw = args.get(key)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1 or raw >= 2**31:
        raise ToolError(f"{key} must be a positive integer")
    return raw


def _text(args: dict[str, Any], key: str, limit: int, *, required: bool = False) -> str | None:
    value = args.get(key)
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            raise ToolError(f"{key} is required")
        return None
    if not isinstance(value, str):
        raise ToolError(f"{key} must be a string")
    text = value.replace("\r\n", "\n").strip()
    if len(text) > limit:
        raise ToolError(f"{key} must be at most {limit} characters")
    return text


def _company(db: Session, args: dict[str, Any]) -> Company:
    """The company named by ``company_id`` or ``name`` (several matches = an error listing the ids)."""
    company_id = _find_company(db, args)
    co = db.get(Company, company_id)
    if co is None:
        raise ToolError(f"No company with company_id {company_id}. Use search_companies to find it.")
    return co


def _contact(db: Session, contact_id: int) -> Contact:
    c = db.get(Contact, contact_id)
    if c is None or c.merged_into_id is not None:
        raise ToolError(f"No person with contact_id {contact_id}. company_details lists the people at a company with their ids.")
    return c


def _target_company(db: Session, args: dict[str, Any]) -> tuple[Company, Contact | None]:
    """company_id / name, or a person's company via contact_id (a given person must belong to the given company)."""
    contact_id = _id(args, "contact_id")
    person = _contact(db, contact_id) if contact_id else None
    if args.get("company_id") is None and _opt_str(args, "name") is None:
        if person is None:
            raise ToolError("Give company_id (or the company name) or contact_id")
        if person.company_id is None:
            raise ToolError(f"{person.full_name or 'That person'} (contact_id {person.id}) is not at any company; give company_id.")
        co = db.get(Company, person.company_id)
        assert co is not None
        return co, person
    co = _company(db, args)
    if person is not None and person.company_id != co.id:
        raise ToolError(f"{person.full_name or 'That person'} (contact_id {person.id}) is not at {co.name}.")
    return co, person


def _follow_up_row(db: Session, args: dict[str, Any]) -> FollowUp:
    fid = _id(args, "follow_up_id")
    if fid is None:
        raise ToolError("follow_up_id is required (due_follow_ups and company_details list follow-ups with their ids)")
    f = db.get(FollowUp, fid)
    if f is None:
        raise ToolError(f"No follow-up with follow_up_id {fid}. due_follow_ups and company_details list follow-ups with their ids.")
    return f


def _view(db: Session, f: FollowUp) -> FollowUpView:
    return followups.views_for(db, [f])[0]


def _recent() -> datetime:
    return utcnow() - DEDUPE_WINDOW


def _done(summary: str, changed: bool, path: str | None, **fields: Any) -> dict[str, Any]:
    return _linked({"changed": changed, "summary": summary, **fields}, path)


# ---------------------------------------------------------------------- 1. stage
def _state(co: Company) -> str | None:
    """The company's position in ``move_to`` target terms (``prospect:contacted``, ``lead:engaged``, ``client``,
    ``closed:dormant``), or None when it is not in the pipeline."""
    if co.off_ramp:
        return f"closed:{co.off_ramp}"
    if co.stage == "client":
        return "client"
    if co.stage in ("prospect", "lead") and co.sub_status:
        return f"{co.stage}:{co.sub_status}"
    return None


def move_company_stage(db: Session, args: dict[str, Any], member: TeamMember) -> dict[str, Any]:
    co = _company(db, args)
    raw = _opt_str(args, "stage")
    if raw is None:
        raise ToolError("stage is required, e.g. prospect:contacted, lead:engaged, client or closed:not_interested")
    kind, sep, sub = raw.lower().partition(":")
    target = f"{kind}:{canonical_stage(sub)}" if kind in ("lead", "prospect") and sep else raw.lower()
    if target not in lifecycle.MOVE_TARGETS:
        raise ToolError(f"stage must be one of: {', '.join(lifecycle.MOVE_TARGETS)}")
    reason = _text(args, "reason", 300)
    before = _state(co)
    if before == target:
        return _done(f"{co.name} is already at {lifecycle.move_label(target)}; nothing changed.", False, _company_path(co.id),
                     company_id=co.id, company=co.name, stage=target, stage_label=lifecycle.move_label(target))
    lifecycle.move_to(db, co.id, target, actor=Actor.of_member(member), why=reason, is_admin=member.role == "admin")
    after = _state(lifecycle.company_row(db, co.id))
    label = lifecycle.move_label(after) if after else lifecycle.move_label(target)
    return _done(f"{co.name} moved to {label}.", True, _company_path(co.id), company_id=co.id, company=co.name,
                 previous_stage=before, previous_stage_label=lifecycle.move_label(before) if before else None,
                 stage=after, stage_label=label)


# ---------------------------------------------------------------------- 2. notes and touches
def add_note(db: Session, args: dict[str, Any], member: TeamMember) -> dict[str, Any]:
    text = _text(args, "text", NOTE_MAX, required=True)
    assert text is not None
    contact_id = _id(args, "contact_id")
    if contact_id is not None and args.get("company_id") is None and _opt_str(args, "name") is None:
        person = _contact(db, contact_id)
        subject_type, subject_id, who, path = "contact", person.id, person.full_name or f"contact {person.id}", f"/contacts/{person.id}"
    else:
        if contact_id is not None:
            raise ToolError("Give either contact_id (a note on the person) or company_id / name (a note on the company), not both")
        co = _company(db, args)
        subject_type, subject_id, who, path = "company", co.id, co.name, _company_path(co.id)
    same = db.scalar(select(TimelineEvent.id).where(
        TimelineEvent.subject_type == subject_type, TimelineEvent.subject_id == subject_id, TimelineEvent.kind == "note",
        TimelineEvent.body == text, TimelineEvent.actor_member_id == member.id, TimelineEvent.occurred_at >= _recent(),
    ).limit(1))
    ids = {f"{subject_type}_id": subject_id}
    if same is not None:
        return _done(f"The same note on {who} was already added; nothing changed.", False, path, note_id=same, **ids)
    item = timeline.add_note(db, subject_type=subject_type, subject_id=subject_id, body=text, actor=Actor.of_member(member))
    return _done(f"Note added to {who}.", True, path, note_id=item.id, **ids)


def log_touch(db: Session, args: dict[str, Any], member: TeamMember) -> dict[str, Any]:
    how = (_opt_str(args, "how") or "").lower()
    if how not in followup_log.HOWS:
        raise ToolError(f"how must be one of: {', '.join(followup_log.HOWS)}")
    text = _text(args, "text", TOUCH_MAX, required=True)
    assert text is not None
    if len(text) < 3:
        raise ToolError("text: write what happened (a few words is enough)")
    happened = _day(args, "happened_on")
    co, person = _target_company(db, args)
    p = lifecycle.primary_prospect(db, co.id)
    if p is None:
        raise ToolError(f"{co.name} is not in the pipeline yet, so there is nowhere to log the touch. Add it to the pipeline in sales0 first.")
    same = db.scalar(select(FollowUpNote.id).where(
        FollowUpNote.prospect_id == p.id, FollowUpNote.raw_text == text, FollowUpNote.how == how,
        FollowUpNote.actor_member_id == member.id, FollowUpNote.created_at >= _recent(),
    ).limit(1))
    if same is not None:
        return _done(f"The same touch on {co.name} was already logged; nothing changed.", False, _company_path(co.id),
                     touch_id=same, company_id=co.id, prospect_id=p.id)
    row = followup_log.add_note(db, None, p.id, text, how=how, happened_on=happened, contact_id=person.id if person else None,
                                actor=Actor.of_member(member), next_followup=False)
    db.refresh(p)
    who = f" with {row.contact_name}" if row.contact_name else ""
    return _done(f"{followup_log.HOW_LABELS[row.how]} touch{who} on {row.happened_on:%d %b} logged for {co.name}.", True,
                 _company_path(co.id), touch_id=row.id, company_id=co.id, prospect_id=p.id, contact_id=row.contact_id,
                 how=row.how, happened_on=row.happened_on.isoformat(),
                 contacted_at=p.contacted_at.isoformat(timespec="seconds") if p.contacted_at else None)


# ---------------------------------------------------------------------- 2b. people (SMA-277)
PERSON_FIELDS = ("full_name", "email", "phone", "title", "linkedin_url", "role")


def _person_fields(view: Any) -> dict[str, Any]:
    return {"full_name": view.full_name, "email": view.email, "phone": view.phone, "title": view.title, "linkedin_url": view.linkedin_url}


def save_person(db: Session, args: dict[str, Any], member: TeamMember) -> dict[str, Any]:
    """Add a person to a company, or update one (contact_id): the same services as the company page's Add person form
    and the person page. An email already on file matches that person instead of making a second one."""
    from sales0.services.crm import contacts as contacts_mod

    vals = {k: _text(args, k, 300 if k != "linkedin_url" else 1000) for k in PERSON_FIELDS}
    contact_id = _id(args, "contact_id")
    co = _company(db, args)
    actor = Actor.of_member(member)
    path = _company_path(co.id)
    if contact_id is None:
        if not (vals["full_name"] or vals["email"] or vals["linkedin_url"]):
            raise ToolError("Give at least full_name, email or linkedin_url")
        from sales0.services.crm import _keys

        existing = contacts_mod._find_match(  # noqa: SLF001  (the same match add_person makes, read before it runs)
            db, emails=_keys.all_emails(vals["email"]), slug=_keys.linkedin_slug_of(vals["linkedin_url"] or "") or None,
            digits=_keys.phone_digits(vals["phone"]), name=vals["full_name"], company_id=co.id)
        before = _person_fields(contacts_mod.views_for(db, [existing])[0]) if existing else None
        view = lifecycle.add_person(db, co.id, full_name=vals["full_name"], email=vals["email"], phone=vals["phone"],
                                    title=vals["title"], linkedin_url=vals["linkedin_url"], role=vals["role"], actor=actor)
        after = _person_fields(view)
        who = view.full_name or view.email or "the person"
        if before is not None and before == after:
            return _done(f"{who} is already at {co.name} with those details; nothing changed.", False, path,
                         company_id=co.id, contact_id=view.id, **after)
        verb = "Updated" if before is not None else "Added"
        return _done(f"{verb} {who} at {co.name}.", True, path, company_id=co.id, contact_id=view.id, **after)
    person = _contact(db, contact_id)
    before = _person_fields(contacts_mod.views_for(db, [person])[0])
    upd = {k: vals[k] for k in ("full_name", "title", "linkedin_url") if vals[k] is not None}
    if upd:
        contacts_mod.update_contact(db, person.id, actor=actor, **upd)
    if vals["email"] and vals["email"].lower() != (before["email"] or "").lower():
        contacts_mod.add_email(db, person.id, vals["email"], primary=True, actor=actor)
    if vals["phone"] and vals["phone"] != before["phone"]:
        contacts_mod.add_phone(db, person.id, vals["phone"], primary=True, actor=actor)
    linked = person.company_id == co.id
    if vals["role"] is not None or not linked:
        lifecycle.set_person_role(db, co.id, person.id, vals["role"])
    after = _person_fields(contacts_mod.views_for(db, [db.get(Contact, person.id)])[0])
    who = after["full_name"] or after["email"] or f"contact {person.id}"
    if before == after and linked and vals["role"] is None:
        return _done(f"{who} already has those details; nothing changed.", False, path, company_id=co.id, contact_id=person.id, **after)
    return _done(f"Updated {who} at {co.name}.", True, path, company_id=co.id, contact_id=person.id, **after)


# ---------------------------------------------------------------------- 3. follow-ups
def create_follow_up(db: Session, args: dict[str, Any], member: TeamMember) -> dict[str, Any]:
    due = _day(args, "due_on")
    if due is None:
        raise ToolError("due_on is required (YYYY-MM-DD)")
    if due < local_today(get_settings().tz):
        raise ToolError("due_on must be today or later")
    note = _text(args, "note", FOLLOW_UP_NOTE_MAX)
    channel = followups.check_channel(_opt_str(args, "channel"))
    assignee = _owner(db, args, "assignee") or member.id
    co, person = _target_company(db, args)
    lead = lifecycle.open_lead_of(db, co.id)
    p = None if lead is not None else lifecycle.primary_prospect(db, co.id)
    if lead is None and p is None:
        raise ToolError(f"{co.name} is not in the pipeline yet, so it cannot have follow-ups. Add it to the pipeline in sales0 first.")
    owner_col, owner_id = (FollowUp.lead_id, lead.id) if lead is not None else (FollowUp.prospect_id, p.id)  # type: ignore[union-attr]
    same = db.scalars(select(FollowUp).where(
        owner_col == owner_id, FollowUp.kind == "custom", FollowUp.due_on == due, FollowUp.done_at.is_(None),
        FollowUp.cancelled_at.is_(None), FollowUp.assignee_member_id == assignee, FollowUp.created_by_member_id == member.id,
        FollowUp.created_at >= _recent(),
    ).limit(5)).all()
    same = [f for f in same if (f.note or None) == (note[:FOLLOW_UP_NOTE_MAX] if note else None)]
    if same:
        v = _view(db, same[0])
        return _done(f"That follow-up for {co.name} already exists; nothing changed.", False, _company_path(co.id),
                     follow_up_id=v.id, company_id=co.id, follow_up=_follow_up(v))
    v = followups.add_custom(
        db, prospect_id=p.id if p is not None else None, lead_id=lead.id if lead is not None else None, due_on=due, note=note,
        actor=Actor.of_member(member), planned_channel=channel, assignee_member_id=assignee,
        contact_id=person.id if person else None,
    )
    who = f", assigned to {v.assignee_name}" if v.assignee_name else ""
    return _done(f"Follow-up for {co.name} on {v.due_on:%d %b %Y}{who}.", True, _company_path(co.id), follow_up_id=v.id,
                 company_id=co.id, follow_up=_follow_up(v))


def snooze_follow_up(db: Session, args: dict[str, Any], member: TeamMember) -> dict[str, Any]:
    f = _follow_up_row(db, args)
    due = _day(args, "due_on")
    if due is None:
        raise ToolError("due_on is required (YYYY-MM-DD): the new due date")
    if due < local_today(get_settings().tz):
        raise ToolError("due_on must be today or later")
    if f.done_at is not None or f.cancelled_at is not None:
        raise ToolError(f"Follow-up {f.id} is already {'done' if f.done_at else 'cancelled'}, so it cannot be snoozed.")
    before = f.due_on
    v = followups.snooze(db, f.id, due, actor=Actor.of_member(member))
    path = _company_path(v.company_id)
    if before == due:
        return _done(f"Follow-up {v.id} is already due on {due:%d %b %Y}; nothing changed.", False, path,
                     follow_up_id=v.id, company_id=v.company_id, follow_up=_follow_up(v))
    return _done(f"Follow-up {v.id} ({v.who}) moved from {before:%d %b} to {due:%d %b %Y}.", True, path, follow_up_id=v.id,
                 company_id=v.company_id, previous_due_on=before.isoformat(), follow_up=_follow_up(v))


def complete_follow_up(db: Session, args: dict[str, Any], member: TeamMember) -> dict[str, Any]:
    f = _follow_up_row(db, args)
    note = _text(args, "note", FOLLOW_UP_NOTE_MAX)
    channel = followups.check_channel(_opt_str(args, "channel"))
    if f.cancelled_at is not None:
        raise ToolError(f"Follow-up {f.id} was cancelled, so it cannot be completed.")
    if f.done_at is not None:
        v = _view(db, f)
        return _done(f"Follow-up {v.id} ({v.who}) was already done; nothing changed.", False, _company_path(v.company_id),
                     follow_up_id=v.id, company_id=v.company_id, follow_up=_follow_up(v))
    v = followups.complete(db, f.id, actor=Actor.of_member(member), note=note, channel=channel)
    how = f" via {v.channel_label}" if v.channel_label else ""
    return _done(f"Follow-up {v.id} ({v.who}) marked done{how}.", True, _company_path(v.company_id), follow_up_id=v.id,
                 company_id=v.company_id, follow_up=_follow_up(v))


# ---------------------------------------------------------------------- 4. e-mail drafts (never sent)
def _draft_result(msg: OutreachMessage, changed: bool, summary: str, company_id: int | None, **fields: Any) -> dict[str, Any]:
    out = _done(summary, changed, f"/outreach/messages/{msg.id}", message_id=msg.id, state=msg.state, company_id=company_id,
                sent=False, **fields)
    if url := _url(_company_path(company_id)):
        out["company_url"] = url
    return out


def _llm() -> Any:
    from sales0.llm import client_or_unavailable

    return client_or_unavailable()


def _draft_for_follow_up(db: Session, f: FollowUp, member: TeamMember) -> dict[str, Any]:
    from sales0.services import followup_drafts

    p = db.get(Prospect, f.prospect_id) if f.prospect_id else None
    company_id = p.company_id if p is not None else None
    elig = followup_drafts.check(db, f, member, require_due=False)
    if not elig.ok:
        existing = db.get(OutreachMessage, elig.message_id) if elig.message_id else None
        if existing is not None and existing.state in PENDING_DRAFT_STATES:
            return _draft_result(existing, False, f"A draft for this follow-up is already waiting for review (e-mail {existing.id}); "
                                 "nothing changed.", company_id, follow_up_id=f.id)
        raise ToolError(f"No e-mail drafted: {elig.reason}.")
    msg = followup_drafts.draft_one(db, _llm(), f, member, require_due=False, elig=elig)
    return _draft_result(msg, True, f"Follow-up e-mail drafted (e-mail {msg.id}). Review, approve and send it in sales0; nothing "
                         "was sent.", company_id, follow_up_id=f.id)


def _draft_first_email(db: Session, co: Company, member: TeamMember) -> dict[str, Any]:
    """The company's first e-mail, like Compose for its primary prospect: one AI call, a draft in the outbox."""
    from sales0.db.models import Enquiry
    from sales0.services.followup_drafts import _primary_email  # noqa: PLC2701 - the same recipient rule as follow-up drafts
    from sales0.services.outreach import drafting
    from sales0.services.research import prospect as prospect_research
    from sales0.services.research import summary as summary_service

    p = lifecycle.primary_prospect(db, co.id)
    if p is None:
        raise ToolError(f"{co.name} is not in the pipeline yet. Add it to the pipeline in sales0 first.")
    mine = (OutreachMessage.prospect_id == p.id) | (OutreachMessage.company_id == co.id)
    waiting = db.scalars(select(OutreachMessage).where(mine, OutreachMessage.state.in_(PENDING_DRAFT_STATES), OutreachMessage.member_id == member.id)
                         .order_by(OutreachMessage.id.desc()).limit(1)).first()
    if waiting is not None:
        return _draft_result(waiting, False, f"You already have a draft for {co.name} waiting for review (e-mail {waiting.id}); "
                             "nothing changed.", co.id)
    if db.scalar(select(OutreachMessage.id).where(mine, OutreachMessage.state == "sent").limit(1)) is not None:
        raise ToolError(f"{co.name} has already been e-mailed and has no follow-up ready to draft. Give the follow_up_id of an "
                        "open e-mail follow-up (company_details lists them), or write the e-mail in sales0.")
    to = _primary_email(db, p)
    if not to:
        raise ToolError(f"No e-mail address on file for {co.name}'s contact, so no draft was written. Add one in sales0 first.")
    enq = db.scalars(select(Enquiry).where(Enquiry.prospect_id == p.id).order_by(Enquiry.date_added.desc(), Enquiry.id.desc()).limit(1)).first()
    requirement = ((enq.requirement_summary or (enq.raw_text or "")[:500]) if enq is not None else "") or p.name
    person = db.get(Contact, p.contact_id) if p.contact_id else None
    first = (person.full_name or "").split()[0] if person is not None and person.full_name else None
    brief, _doc = prospect_research.brief_for_drafting(db, p.id)
    msg = drafting.generate_draft(
        db, _llm(), member, to=to, company=co.name, requirement=requirement, first_name=first, brief=brief,
        account_summary=summary_service.summary_for_drafting(db, p.id), enquiry_id=enq.id if enq is not None else None,
        prospect_id=p.id, company_id=co.id,
    )
    return _draft_result(msg, True, f"First e-mail to {co.name} drafted (e-mail {msg.id}). Review, approve and send it in sales0; "
                         "nothing was sent.", co.id)


def draft_outreach_email(db: Session, args: dict[str, Any], member: TeamMember) -> dict[str, Any]:
    from sales0.llm import LLMAuthError, LLMModelNotFound

    try:
        if args.get("follow_up_id") is not None:
            return _draft_for_follow_up(db, _follow_up_row(db, args), member)
        co = _company(db, args)
        nxt = db.scalars(select(FollowUp).join(Prospect, Prospect.id == FollowUp.prospect_id).where(
            Prospect.company_id == co.id, FollowUp.kind.in_(followups.AUTO_KINDS), FollowUp.done_at.is_(None),
            FollowUp.cancelled_at.is_(None),
        ).order_by(FollowUp.due_on, FollowUp.id).limit(1)).first()
        if nxt is not None:
            return _draft_for_follow_up(db, nxt, member)
        return _draft_first_email(db, co, member)
    except (LLMAuthError, LLMModelNotFound) as exc:
        db.commit()  # keep the llm_calls row, like the web route
        raise ToolError(f"The AI service refused the request ({type(exc).__name__}), so no draft was written. Ask a sales0 admin "
                        "to check the AI settings.") from None
    except LLMError:
        raise ToolError("The AI service is unavailable right now, so no draft was written. Try again in a minute.") from None


# ---------------------------------------------------------------------- registry
_ASKER = {"type": "string", "description": "Filled in by Zer0: the Slack user id of the person asking (audit trail)."}
_COMPANY_ID = {"type": "integer", "minimum": 1, "description": "The company's id (from search_companies / company_details; preferred)."}
_NAME = {"type": "string", "description": "The company name, if you have no id. Several matches are an error listing the ids."}
_CONTACT_ID = {"type": "integer", "minimum": 1, "description": "A person's id (company_details lists people with their ids)."}
_FOLLOW_UP_ID = {"type": "integer", "minimum": 1, "description": "The follow-up's id (from due_follow_ups or company_details)."}
_DAY = {"type": "string", "format": "date"}
_CHANNEL = {"type": "string", "enum": list(followups.CHANNEL_LABELS)}
_WRITE = (" WRITE: Zer0 asks the person to confirm first; needs the editor role in sales0; the change is made in the asker's "
          "name. The result says what changed (changed=false = it was already so) and links to the record (`url`).")

WRITE_TOOLS: list[Tool] = [
    Tool(
        "move_company_stage",
        "sales0 CRM: move a company (prospect / lead / customer) to another pipeline stage, exactly like dragging its card "
        "on the board. stage is `prospect:<new|contacted|follow_up|final_follow_up>`, `lead:<qualified|engaged|on_hold>`, "
        "`client`, or `closed:<not_interested|no_response|dormant|do_not_contact|lost_client>` (no_response = never replied; "
        "dormant = replied or showed interest earlier, then went quiet). Give company_id (preferred) or name." + _WRITE,
        {"type": "object", "properties": {
            "company_id": _COMPANY_ID, "name": _NAME,
            "stage": {"type": "string", "enum": list(lifecycle.MOVE_TARGETS), "description": "Where the company goes."},
            "reason": {"type": "string", "maxLength": 300, "description": "Optional: why (kept on the timeline; used as the close reason)."},
            "asker_slack_id": _ASKER}, "required": ["stage"], "additionalProperties": False},
        move_company_stage, write=True,
    ),
    Tool(
        "add_note",
        "sales0 CRM: add a team note to a company (company_id or name) or to a person (contact_id). Plain notes only; to "
        "record a call / e-mail / meeting that happened use log_touch." + _WRITE,
        {"type": "object", "properties": {
            "company_id": _COMPANY_ID, "name": _NAME, "contact_id": _CONTACT_ID,
            "text": {"type": "string", "minLength": 1, "maxLength": NOTE_MAX, "description": "The note."},
            "asker_slack_id": _ASKER}, "required": ["text"], "additionalProperties": False},
        add_note, write=True,
    ),
    Tool(
        "log_touch",
        "sales0 CRM: log a contact that happened (a call, WhatsApp, LinkedIn message, e-mail sent outside sales0, meeting) "
        "on a company's follow-up log, optionally with the person it was with (contact_id). The first touch of a "
        "prospect records its contact date and schedules the usual follow-ups, as in the app; the stage is not moved "
        "(use move_company_stage). Does not create an extra next follow-up (use create_follow_up)." + _WRITE,
        {"type": "object", "properties": {
            "company_id": _COMPANY_ID, "name": _NAME,
            "contact_id": {**_CONTACT_ID, "description": "Optional: who it was with (their company is used when no company is given)."},
            "how": {"type": "string", "enum": list(followup_log.HOWS)},
            "text": {"type": "string", "minLength": 3, "maxLength": TOUCH_MAX, "description": "What happened."},
            "happened_on": {**_DAY, "description": "Optional, YYYY-MM-DD, not in the future (default today)."},
            "asker_slack_id": _ASKER}, "required": ["how", "text"], "additionalProperties": False},
        log_touch, write=True,
    ),
    Tool(
        "save_person",
        "sales0 CRM: add a person (contact) to a company with their name, email, phone, title, LinkedIn URL and role, as "
        "the company page's Add person form does. An email already on file matches that person (their details are filled "
        "in) instead of making a duplicate. To change someone already in sales0, give their contact_id (company_details "
        "lists people with their ids): the given fields are updated, a new email or phone becomes their primary one, and "
        "they are linked to the company. Give company_id (preferred) or name." + _WRITE,
        {"type": "object", "properties": {
            "company_id": _COMPANY_ID, "name": _NAME,
            "contact_id": {**_CONTACT_ID, "description": "Optional: update this person instead of adding one."},
            "full_name": {"type": "string", "maxLength": 200}, "email": {"type": "string", "maxLength": 300},
            "phone": {"type": "string", "maxLength": 60}, "title": {"type": "string", "maxLength": 200, "description": "Job title."},
            "linkedin_url": {"type": "string", "maxLength": 1000, "description": "Their LinkedIn profile (linkedin.com/in/...)."},
            "role": {"type": "string", "maxLength": 100, "description": "Optional: their role at this company, e.g. Decision maker, HR / L&D, Influencer."},
            "asker_slack_id": _ASKER}, "additionalProperties": False},
        save_person, write=True,
    ),
    Tool(
        "create_follow_up",
        "sales0 CRM: schedule a follow-up (a 'do this later') for a company, assigned to a team member (default: the "
        "asker), optionally with a person (contact_id), a planned channel and a note. It goes on the open lead if the "
        "company has one, else on its prospect." + _WRITE,
        {"type": "object", "properties": {
            "company_id": _COMPANY_ID, "name": _NAME,
            "contact_id": {**_CONTACT_ID, "description": "Optional: the person to follow up with."},
            "due_on": {**_DAY, "description": "YYYY-MM-DD, today or later."},
            "note": {"type": "string", "maxLength": FOLLOW_UP_NOTE_MAX, "description": "Optional: what to do."},
            "channel": {**_CHANNEL, "description": "Optional: how it is planned (default email)."},
            "assignee": {"type": "string", "description": "Optional: the team member who does it (name); default the asker."},
            "asker_slack_id": _ASKER}, "required": ["due_on"], "additionalProperties": False},
        create_follow_up, write=True,
    ),
    Tool(
        "snooze_follow_up",
        "sales0 CRM: move an open follow-up to a new due date (snooze)." + _WRITE,
        {"type": "object", "properties": {
            "follow_up_id": _FOLLOW_UP_ID, "due_on": {**_DAY, "description": "The new due date, YYYY-MM-DD, today or later."},
            "asker_slack_id": _ASKER}, "required": ["follow_up_id", "due_on"], "additionalProperties": False},
        snooze_follow_up, write=True,
    ),
    Tool(
        "complete_follow_up",
        "sales0 CRM: mark a follow-up done, optionally saying how it was done (channel) with a short note. Completing one "
        "that is already done changes nothing." + _WRITE,
        {"type": "object", "properties": {
            "follow_up_id": _FOLLOW_UP_ID,
            "channel": {**_CHANNEL, "description": "Optional: how it was done."},
            "note": {"type": "string", "maxLength": FOLLOW_UP_NOTE_MAX, "description": "Optional: the outcome."},
            "asker_slack_id": _ASKER}, "required": ["follow_up_id"], "additionalProperties": False},
        complete_follow_up, write=True,
    ),
    Tool(
        "draft_outreach_email",
        "sales0 outreach: have the AI write an e-mail DRAFT in the asker's sales0 outbox, for review. It NEVER sends: the "
        "person reviews, approves and sends it in the sales0 app (link in the result). Give follow_up_id for a follow-up "
        "e-mail, or company_id / name: the company's next open e-mail follow-up is drafted, or its first e-mail if it was "
        "never e-mailed. Refused with the reason when it cannot be drafted (no address, unsubscribed, do not contact, "
        "the thread is another team member's, ...). Returns the draft's id and state, never its text." + _WRITE,
        {"type": "object", "properties": {
            "follow_up_id": _FOLLOW_UP_ID, "company_id": _COMPANY_ID, "name": _NAME,
            "asker_slack_id": _ASKER}, "additionalProperties": False},
        draft_outreach_email, write=True,
    ),
]

# the ids an audit line may carry (never free text)
AUDIT_KEYS = ("company_id", "contact_id", "prospect_id", "follow_up_id", "message_id", "note_id", "touch_id")


def audit_ids(result: dict[str, Any]) -> dict[str, int]:
    return {k: v for k, v in result.items() if k in AUDIT_KEYS and isinstance(v, int) and not isinstance(v, bool)}

