"""Pipeline pages (Phase 2): prospects, leads and clients with their detail pages, the
Due-today panel, notes, follow-ups and stage moves.

Routes never touch ORM objects: they call ``services.crm.*`` and render its view models.
Every mutating route answers three kinds of caller:

* htmx: updated fragments swapped out-of-band (``hx-swap="none"`` on the forms) + a toast;
* plain browser forms: ``303`` back with a flash message;
* JSON (``Accept: application/json``): the usual envelope.

A ``DomainError`` is re-raised for htmx / JSON (the envelope turns it into a toast / error)
and shown as a red flash for plain forms, exactly like ``web/routes/outreach.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import timedelta
from typing import Any, Literal
from urllib.parse import parse_qsl, urlsplit

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, Response
from sqlalchemy import select as select_
from sqlalchemy.orm import Session

from sales0.clock import local_today
from sales0.config import get_settings
from sales0.db.engine import get_db
from sales0.db.models import Company as Company_
from sales0.db.models import Prospect as Prospect_
from sales0.db.models import TeamMember
from sales0.db.models.enums_crm import COMPANY_SUB_STATUSES, LEAD_OPEN_STAGES
from sales0.errors import DomainError
from sales0.llm import LLMAuthError, LLMClient, LLMModelNotFound
from sales0.services import followup_drafts as followup_drafts_service
from sales0.services.crm import characteristics as characteristics_service
from sales0.services.crm import clients as clients_service
from sales0.services.crm import companies as companies_service
from sales0.services.crm import company_pipeline as company_pipeline_service
from sales0.services.crm import deals as deals_service
from sales0.services.crm import flags as flags_service
from sales0.services.crm import followups as followups_service
from sales0.services.crm import leads as leads_service
from sales0.services.crm import lifecycle as lifecycle_service
from sales0.services.crm import pipeline as pipeline_service
from sales0.services.crm import priority as priority_service
from sales0.services.crm import prospects as prospects_service
from sales0.services.crm import timeline as timeline_service
from sales0.services.crm.company_pipeline import NOT_ON_ENQUIRY_BOARD
from sales0.services.crm.stages import LEAD_STAGES, PROSPECT_STAGES, STAGE_LABELS
from sales0.services.research import auto as research_auto
from sales0.web import offering_filter
from sales0.web.acting import (
    clear_flash,
    get_acting_member,
    get_acting_member_optional,
    pop_flash,
)
from sales0.web.context import (
    PathId,
    actor_of,
    crm_done,
    crm_guard,
    current_offering_id,
    flash_redirect,
    is_htmx,
    opt_int,
    opt_str,
    page_number,
    parse_date,
    parse_local_datetime,
    qs,
    render_html,
    render_page,
    toast_html,
)
from sales0.web.envelope import ok as envelope_ok
from sales0.web.envelope import wants_json

router = APIRouter()

VIEWS = ("board", "list")
STATUSES = ("open", "closed", "converted", "all")
FLAGS = ("repeat_poster", "competitor_mention", "no_follow_up")
SOURCES = ("enquiry", "sheet", "manual", "import")
CLOSE_REASONS: tuple[tuple[str, str], ...] = (
    ("no_response", "No response"),
    ("dormant", "Dormant (went quiet)"),
    ("lost", "Lost"),
    ("not_interested", "Not interested"),
)
CLIENT_STATUSES: tuple[tuple[str, str], ...] = (("active", "Active"), ("legacy", "Legacy"))
OPEN_LEAD_STAGES = LEAD_OPEN_STAGES
CATEGORY_CHOICES: tuple[tuple[str, str], ...] = (
    ("relevant_prospect", "Relevant prospect"), ("channel_partner", "Channel partner"), ("competitor", "Competitor"),
)


def _stage_options(stages: tuple[str, ...]) -> list[tuple[str, str]]:
    return [(key, STAGE_LABELS.get(key, key)) for key in stages]


PROSPECT_STAGE_OPTIONS = _stage_options(PROSPECT_STAGES)
LEAD_STAGE_OPTIONS = _stage_options(LEAD_STAGES)


# ---------------------------------------------------------------------- shared helpers
def _today():  # noqa: ANN202
    return local_today(get_settings().tz)


def _clock_ctx() -> dict[str, Any]:
    return {"today": _today(), "one_day": timedelta(days=1)}


def _safe_next(value: str | None) -> str | None:
    """A same-site ``/pipeline...`` path (open-redirect safe) or None."""
    text = (value or "").strip()
    if not text.startswith("/pipeline") or text.startswith("//") or "\\" in text:
        return None
    return text


def get_llm() -> LLMClient:
    """LLM seam for the follow-up drafts / notes (``sales0.llm.set_llm_client`` in tests). With no API key a stand-in
    whose calls raise the auth error, so a route that only might use the AI (a follow-up note) still works."""
    from sales0.llm import client_or_unavailable

    return client_or_unavailable()


def _safe_back(value: str | None, default: str) -> str:
    """A same-site /pipeline or /outreach path (open-redirect safe), else ``default``."""
    text = (value or "").strip()
    if text.startswith(("/pipeline", "/outreach")) and not text.startswith("//") and "\\" not in text:
        return text
    return default


def _page(request: Request, db: Session, template: str, ctx: dict[str, Any]) -> HTMLResponse:
    flash = pop_flash(request)
    response = render_page(request, db, template, {**_clock_ctx(), **ctx, "flash": flash})
    if flash:
        clear_flash(response)
    return response


def _json(data: Any) -> Response:
    return envelope_ok(data.model_dump(mode="json") if hasattr(data, "model_dump") else data)


def _fragments(request: Request, parts: list[tuple[str, dict[str, Any]]], message: str, kind: str = "ok") -> HTMLResponse:
    body = "".join(render_html(request, template, {**_clock_ctx(), **ctx, "oob": True}) for template, ctx in parts)
    return HTMLResponse(body + toast_html(message, kind))


# ---------------------------------------------------------------------- list page
TABS = ("enquiries", "prospects", "leads", "clients")
DEFAULT_TAB = "enquiries"
TAB_LABELS = {"enquiries": "Enquiry pipeline", "prospects": "Prospects", "leads": "Leads", "clients": "Customers"}
TAB_HELP = {
    "enquiries": "What is this? Inbound enquiries whose company is still New. Move a company on when you reach out (drag the "
                 "card or press Move…): companies only move when someone moves them. A company is only ever on one board. "
                 "Enquiries still to review stay in the Inbox; + Add an enquiry pastes one in by hand.",
    "prospects": "What is this? Companies in the outreach cadence: New (cold-list companies), Contacted, Follow-up 1, "
                 "Follow-up 2, Final follow-up. Drag a card (or press Move…) to change its status; nothing moves a company "
                 "by itself. Meeting scheduled makes it a lead (Leads board).",
    "leads": "What is this? Companies in conversation: Meeting scheduled, Assessment, Proposal sent, Interviews, On hold. "
             "Won moves the company to Customers; Lost or No response closes it (Companies → Archived).",
    "clients": "What is this? Companies that have bought from us, with their characteristics, priority and next follow-up. "
               "A new enquiry from a customer is an upsell, not a new prospect. Marked customer by mistake? Open the company and "
               "use the … menu to move it back to Leads or Prospects.",
}
TAB_OF_STAGE = {"prospect": "prospects", "lead": "leads", "client": "clients", "closed": "prospects"}


def _move_ctx() -> dict[str, Any]:
    """The move popup's statuses (all of them, grouped) and what each one means (column / badge tooltips)."""
    from sales0.services.crm.status_help import STATUS_HELP

    groups: list[tuple[str, list[tuple[str, str, str]]]] = [
        ("Prospects", [(f"prospect:{s}", lifecycle_service.SUB_LABELS[s], STATUS_HELP[s]) for s in COMPANY_SUB_STATUSES["prospect"]]),
        ("Leads", [(f"lead:{s}", lifecycle_service.SUB_LABELS[s], STATUS_HELP[s]) for s in COMPANY_SUB_STATUSES["lead"]]),
        ("Customer", [("client", "Customer (won)", STATUS_HELP["active"])]),
        ("Close", [(f"closed:{k}", label, lifecycle_service.CLOSE_HELP[k]) for k, label in (
            ("not_interested", "Not interested / Lost"), ("no_response", "No response"), ("dormant", "Dormant"),
            ("do_not_contact", "Do not contact"))]),
    ]
    help_map = {t: h for _g, items in groups for t, _l, h in items}
    help_map["client"] = STATUS_HELP["active"]
    return {"move_targets": groups, "move_help": help_map}
STAGE_OF_TAB = {"prospects": "prospect", "leads": "lead", "clients": "client"}


def _normalise(raw: dict[str, Any], default_offering: int | None = None) -> dict[str, Any]:
    """Query string -> params. ``offering``: an explicit id (or ``all``) wins over ``default_offering`` (the global
    header filter, SMA-32). ``tab`` wins; the old bookmarks still work: ``?view=companies`` (the former Companies
    toggle) is the Prospects tab, ``?view=enquiries`` the Enquiries tab, ``?stage=prospect|lead|client|closed`` and the
    older ``?tab=prospects|leads|clients`` pick the matching tab."""
    stage_raw = str(raw.get("stage") or "")
    tab = str(raw.get("tab") or "")
    if tab not in TABS:
        if stage_raw in TAB_OF_STAGE:
            tab = TAB_OF_STAGE[stage_raw]
        elif raw.get("view") == "companies":
            tab = "prospects"
        elif raw.get("view") == "enquiries":
            tab = "enquiries"
        else:
            tab = DEFAULT_TAB
    closed = stage_raw == "closed" or str(raw.get("closed") or "") in ("1", "true", "on")
    view = raw.get("layout") if raw.get("layout") in VIEWS else ("list" if raw.get("view") == "list" else "")
    sub = str(raw.get("sub") or "")
    owner = str(raw.get("owner") or "").strip()
    if tab != "enquiries" or not (owner == "none" or _id_of(owner) is not None):
        owner = ""  # SMA-172: Enquiries tab only; a member id is checked against the team in _pipeline_ctx
    return {
        "tab": tab,
        "layout": view,
        "q": (raw.get("q") or "").strip()[:200],
        "sub": sub if any(sub in v for v in COMPANY_SUB_STATUSES.values()) else "",
        "closed": "1" if closed and tab != "enquiries" else "",
        "flag": raw.get("flag") if raw.get("flag") in FLAGS else "",
        "characteristic": str(raw.get("characteristic") or "") if _id_of(raw.get("characteristic")) is not None else "",
        "priority": raw.get("priority") if raw.get("priority") in ("high", "medium", "low", "none") else "",
        "owner": owner,
        # SMA-285: follow-up set or not, Enquiries and Prospects tabs
        "fu": raw.get("fu") if raw.get("fu") in ("set", "none") and tab in ("enquiries", "prospects") else "",
        "category": raw.get("category") if raw.get("category") in ("relevant_prospect", "channel_partner", "competitor") else "",
        "offering": offering_filter.resolve(raw.get("offering"), default_offering)[0],
        "sort": "priority" if raw.get("sort") == "priority" else "",
        "page": page_number(raw.get("page")),
    }


def _offering_id(params: dict[str, Any]) -> int | None:
    return offering_filter.resolve(params.get("offering"), None)[1]


def _id_of(value: Any) -> int | None:
    """A row id from a query/form string: ASCII digits only, 1..2**31-1, else None. ``str.isdigit`` alone lets '²' or
    Arabic-Indic digits through (int() rejects or silently converts them), so every id parse in this module goes here."""
    text = value if isinstance(value, str) else ""
    if not (text.isascii() and text.isdigit()):
        return None
    number = int(text)
    return number if 0 < number < 2**31 else None


def _trait_id(params: dict[str, Any]) -> int | None:
    return _id_of(params.get("characteristic"))


def _offering_options(db: Session) -> list[Any]:
    from sales0.services import offerings as offerings_service

    return offerings_service.list_offerings(db, include_inactive=True)


def _trait_options(db: Session) -> list[Any]:
    return characteristics_service.list_characteristics(db)


def _owner_options(db: Session) -> list[TeamMember]:
    """SMA-172: every team member (inactive ones too, labelled), by name."""
    return list(db.scalars(select_(TeamMember).order_by(TeamMember.name, TeamMember.id)))


def _owner_filter(params: dict[str, Any], members: list[TeamMember]) -> int | Literal["none"] | None:
    """``params["owner"]`` -> the ``enquiry_board`` argument; an id that is no member is dropped from ``params`` (Any)."""
    value = params.get("owner") or ""
    if value == "none":
        return "none"
    number = _id_of(value)
    if number is not None and any(m.id == number for m in members):
        return number
    params["owner"] = ""
    return None


def _pipeline_ctx(db: Session, raw: dict[str, Any], default_offering: int | None = None) -> dict[str, Any]:
    params = _normalise(raw, default_offering)
    trait = _trait_id(params)
    offering_id = _offering_id(params)
    tab = params["tab"]
    ctx: dict[str, Any] = {"params": params, "characteristic_options": _trait_options(db), "priority_choices": priority_service.FILTER_CHOICES,
                           "category_choices": CATEGORY_CHOICES, "tab_help": TAB_HELP[tab],
                           "offering_options": _offering_options(db), **_move_ctx()}
    if tab == "enquiries":
        owner_options = _owner_options(db)
        owner_filter = _owner_filter(params, owner_options)
        ctx.update(owner_options=owner_options, owner_filter=owner_filter)
        ctx.update(layout="board", enquiry_board=company_pipeline_service.enquiry_board(
            db, q=params["q"] or None, characteristic_id=trait, priority_filter=params["priority"] or None,
            category=params["category"] or None, offering_id=offering_id, owner=owner_filter, follow_up=params["fu"] or None),
            deal_options=[(k, deals_service.deal_label(k)) for k in deals_service.SETTABLE
                          if k not in NOT_ON_ENQUIRY_BOARD],  # SMA-138
            research_overview=research_auto.overview(db))
    else:
        # clients are a list by default (a board of one column adds nothing); prospects and leads default to the board
        layout = params["layout"] or ("list" if tab == "clients" else "board")
        if tab == "clients" or params["sub"] or params["closed"]:
            layout = "list"
        ctx["layout"] = layout
        common = dict(q=params["q"] or None, characteristic_id=trait, priority_filter=params["priority"] or None,
                      category=params["category"] or None, flag=params["flag"] or None, sort=params["sort"] or None,
                      offering_id=offering_id, follow_up=params["fu"] or None)
        if layout == "board":
            ctx["company_board"] = company_pipeline_service.tab_board(db, tab, **common)
        else:
            page = company_pipeline_service.company_list(
                db, stage=STAGE_OF_TAB[tab], sub_status=params["sub"] or None, closed=bool(params["closed"]), page=params["page"], **common)
            ctx.update(items=page.items, total=page.total, page=page.page, page_size=page.page_size)
    ctx["next"] = "/pipeline?" + qs({**params, "page": params["page"] if params["page"] > 1 else None})
    return ctx


def _tab_counts(db: Session, offering_id: int | None = None) -> list[tuple[str, str, int]]:
    c = company_pipeline_service.counts(db, offering_id=offering_id)
    return [("enquiries", "Enquiry pipeline", c["enquiries"]), ("prospects", "Prospects", c["prospect"]), ("leads", "Leads", c["lead"]),
            ("clients", "Customers", c["client"])]


@router.get("/pipeline", response_class=HTMLResponse)
def pipeline_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    ctx = _pipeline_ctx(db, dict(request.query_params), current_offering_id(request, db))
    if is_htmx(request):
        return HTMLResponse(render_html(request, "pipeline/_body.html", {**_clock_ctx(), **ctx}))
    ctx.update(tabs=_tab_counts(db, _offering_id(ctx["params"])))
    return _page(request, db, "pipeline/page.html", ctx)


@router.get("/api/pipeline/summary")
def api_summary(db: Session = Depends(get_db)) -> Response:
    return _json(pipeline_service.summary(db))


@router.get("/api/prospects/{prospect_id}")
def api_prospect(prospect_id: PathId, db: Session = Depends(get_db)) -> Response:
    return _json(prospects_service.get_prospect(db, prospect_id))


def _board_refresh(request: Request, db: Session, next_url: str, message: str) -> HTMLResponse:
    """After a stage change from a board card: re-render the body the card came from."""
    raw = dict(parse_qsl(urlsplit(next_url).query))
    ctx = _pipeline_ctx(db, raw, current_offering_id(request, db))
    parts = [("pipeline/_body.html", ctx)]
    return _fragments(request, parts, message)


@router.post("/pipeline/move", response_model=None)
def board_move(
    request: Request, company_id: str = Form(""), target: str = Form(""), why: str = Form(""), meeting_at: str = Form(""),
    next: str = Form(""), db: Session = Depends(get_db), member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    """A board drag (or the card's Move… button): the company goes to ``target`` with the move popup's answers. A manual
    status: the automatic status holds until the next real outreach. The board is re-rendered in place."""
    back = _safe_next(next) or "/pipeline"
    cid = _id_of(company_id)

    def run() -> Response:
        if cid is None:
            raise DomainError("bad_request", "Pick a company to move.", 400)
        lifecycle_service.move_to(db, cid, target, actor=actor_of(member), why=opt_str(why), meeting_at=parse_local_datetime(meeting_at),
                                  is_admin=bool(member is not None and member.role == "admin"))
        text = f"{lifecycle_service.company_row(db, cid).name}: {lifecycle_service.move_label(target)}."
        if wants_json(request):
            return envelope_ok({"message": text})
        if is_htmx(request):
            return _board_refresh(request, db, back, text)
        return flash_redirect(back, text)

    return crm_guard(request, back, run, db)


# ---------------------------------------------------------------------- prospect detail


def _header_ctx(db: Session, p: Any, member: TeamMember | None = None) -> dict[str, Any]:
    from sales0.services.team import members as members_service
    from sales0.web.routes.followup_section import summary_ctx

    return {"p": p, "life": lifecycle_service.life_view(db, p.company_id) if p.company_id else None,
            **summary_ctx(db, p.company_id, p.contacted_at if not p.contacted_estimated else None),
            "co": companies_service.get_company(db, p.company_id) if p.company_id else None,
            "characteristic_options": _trait_options(db), "is_admin": bool(member is not None and member.role == "admin"),
            "team_members": members_service.list_members(db, include_inactive=False)}


def _prospect_parts(db: Session, prospect_id: PathId, member: TeamMember | None = None) -> tuple[Any, list[tuple[str, dict[str, Any]]]]:
    p = prospects_service.get_prospect(db, prospect_id)
    base = f"/pipeline/prospects/{p.id}"
    tl = timeline_service.list_timeline(db, company_id=p.company_id) if p.company_id else p.timeline
    parts = [
        ("pipeline/_prospect_header.html", _header_ctx(db, p, member)),
        ("pipeline/_timeline.html", {"timeline": tl, "base": base}),
    ]
    if p.company_id:  # SMA-203: the follow-up section (lead-aware) re-renders with the rest
        from sales0.web.routes import followup_section

        target, can_act = followup_section.target_for_company(db, p.company_id)
        if target is not None:
            parts.append(("pipeline/_followups.html", followup_section.section_ctx(db, target, member, can_act=can_act)))
    return p, parts


NEXT_FOLLOW_UP_DAYS = 2  # SMA-96: "Create the next follow-up" is offered this many days ahead


def _followups_ctx(p: Any, base: str, no_fu: bool, db: Session | None = None, member: TeamMember | None = None) -> dict[str, Any]:
    """The follow-ups card: open + done follow-ups, the channel choices and, before the first contact, the planned
    Follow-up 1 / 2 / Final dates (editable in the Log contact form; they become live follow-ups when it is saved)."""
    can_act = p.status == "open" and p.lead is None
    needs_contact = can_act and (p.contacted_at is None or bool(p.contacted_estimated))
    info = _draft_info(db, p, member) if db is not None and can_act else {}
    today = _today()
    from datetime import timedelta as _td

    from sales0.config import get_settings as _settings
    from sales0.services.crm import followup_log
    from sales0.services.team import members as members_service

    auto = _settings().followup_auto_schedule
    return {
        "follow_ups": p.follow_ups, "base": base, "can_act": can_act, "no_follow_up": no_fu,
        "channels": list(followups_service.CHANNEL_LABELS.items()),
        "fu_plan": followups_service.plan(_today()) if needs_contact and auto else [],
        "needs_contact": needs_contact and auto,
        "fu_notes": followup_log.notes_for(db, p.id) if db is not None else [],
        "fu_people": followup_log.people_for(db, p.id) if db is not None else [],
        "fu_hows": list(followup_log.HOW_LABELS.items()), "ai_down": _ai_down(db),
        "team": [(m.id, m.name) for m in members_service.list_members(db, include_inactive=False)] if db is not None else [],
        "me_id": member.id if member is not None else None, "next_default": today + _td(days=NEXT_FOLLOW_UP_DAYS),
        "draft_info": info, "prospect_id": p.id,
        "draft_due_ready": sum(1 for v in p.follow_ups if not v.done and v.due_on <= today and info.get(v.id) is not None and info[v.id].ok),
    }  # fmt: skip


def _ai_down(db: Session | None) -> bool:
    if db is None:
        return False
    from sales0.services import ai_status

    try:
        return ai_status.status(db).down
    except Exception:  # noqa: BLE001 - the form must render whatever the AI check does
        return False


def _draft_info(db: Session, p: Any, member: TeamMember | None) -> dict[int, Any]:
    """Per open email follow-up of the prospect: can an AI email draft be written (or why not)."""
    from sales0.db.models import FollowUp

    rows = [f for f in (db.get(FollowUp, v.id) for v in p.follow_ups if not v.done) if f is not None]
    return followup_drafts_service.explain(db, rows, member)


def _company_url(db: Session, prospect_id: int) -> str:
    from sales0.db.models import Prospect

    cid = db.scalar(select_(Prospect.company_id).where(Prospect.id == prospect_id))
    return f"/companies/{cid}" if cid else "/pipeline"


def _prospect_action(
    request: Request, db: Session, prospect_id: PathId, action: Callable[[], str], *, next_url: str | None = None,
    member: TeamMember | None = None,
) -> Response:
    """Run a prospect mutation; ``action`` returns the success message."""
    back = next_url or _company_url(db, prospect_id)

    def run() -> Response:
        message = action()
        if wants_json(request):
            return _json(prospects_service.get_prospect(db, prospect_id))
        if is_htmx(request):
            if next_url:
                return _board_refresh(request, db, next_url, message)
            return _fragments(request, _prospect_parts(db, prospect_id, member or get_acting_member_optional(request, db))[1], message)
        return flash_redirect(back, message)

    return crm_guard(request, back, run, db)


@router.post("/pipeline/prospects", response_model=None)
def create_prospect(
    request: Request,
    name: str = Form(""),
    company: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    linkedin_url: str = Form(""),
    website: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def run() -> Response:
        who = name.strip() or company.strip()  # the form asks for the company; a person is optional
        if not who:
            raise DomainError("prospect_invalid", "A company needs a name.", 400)
        view = prospects_service.create_manual(
            db, name=who, company=opt_str(company), email=opt_str(email), phone=opt_str(phone),
            linkedin_url=opt_str(linkedin_url), website=opt_str(website), notes=opt_str(notes), actor=actor_of(member),
        )  # fmt: skip
        if wants_json(request):
            return envelope_ok(view.model_dump(mode="json"), 201)
        return crm_done(request, f"/companies/{view.company_id}" if view.company_id else "/pipeline", f"Added {view.company_name or view.name}.")

    return crm_guard(request, "/pipeline", run, db)


@router.post("/pipeline/prospects/{prospect_id}/stage", response_model=None)
def prospect_stage(
    request: Request,
    prospect_id: PathId,
    stage: str = Form(""),
    note: str = Form(""),
    next: str = Form(""),  # noqa: A002 - form field name
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        view = prospects_service.move_stage(db, prospect_id, stage, actor=actor_of(member), note=opt_str(note))
        return f"Moved to {view.stage_label}."

    return _prospect_action(request, db, prospect_id, act, next_url=_safe_next(next))


@router.post("/pipeline/prospects/{prospect_id}/priority", response_model=None)
def prospect_priority(
    request: Request,
    prospect_id: PathId,
    priority: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        p = priority_service.set_priority(db, prospect_id, priority, actor=actor_of(member))
        if p.priority_source == "manual":
            return f"Priority set to {priority_service.LABELS[p.priority or 'low']}."
        return "Priority is automatic again" + (f" ({priority_service.LABELS[p.priority]})." if p.priority else ".")

    return _prospect_action(request, db, prospect_id, act)


@router.post("/pipeline/prospects/{prospect_id}/enquiries/{enquiry_id}/category", response_model=None)
def prospect_enquiry_category(
    request: Request,
    prospect_id: PathId,
    enquiry_id: PathId,
    category: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    """E3: change an enquiry's category from the prospect page. Channel partner ticks Partner on the prospect; Competitor
    only labels it here (the Inbox / Competitors registry files it)."""
    from sales0.db.models import Enquiry
    from sales0.services import categories

    def act() -> str:
        e = db.get(Enquiry, enquiry_id)
        if e is None or e.prospect_id != prospect_id:
            raise DomainError("not_found", "That enquiry is not linked to this prospect.", 404)
        categories.set_category(db, enquiry_id, category, actor_user_id=member.id if member else None)
        return f"Category set to {categories.label(category.strip().lower())}."

    return _prospect_action(request, db, prospect_id, act)


@router.post("/pipeline/prospects/{prospect_id}/response", response_model=None)
def prospect_response(
    request: Request,
    prospect_id: PathId,
    note: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        prospects_service.record_response(db, prospect_id, actor=actor_of(member), note=opt_str(note))
        return "Response recorded."

    return _prospect_action(request, db, prospect_id, act)


@router.post("/pipeline/prospects/{prospect_id}/convert", response_model=None)
def prospect_convert(
    request: Request,
    prospect_id: PathId,
    stage: str = Form("qualified"),
    meeting_at: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    back = _company_url(db, prospect_id)

    def run() -> Response:
        cid = db.scalar(select_(Prospect_.company_id).where(Prospect_.id == prospect_id))
        if cid is None:
            raise DomainError("not_found", "That item no longer exists - refresh the page.", 404)
        lifecycle_service.mark_lead(db, cid, stage=stage or "qualified", meeting_at=parse_local_datetime(meeting_at),
                                    actor=actor_of(member))
        if wants_json(request):
            return envelope_ok(lifecycle_service.life_view(db, cid).model_dump(mode="json"), 201)
        return crm_done(request, back, "Marked as a lead.")

    return crm_guard(request, back, run, db)


@router.post("/pipeline/prospects/{prospect_id}/close", response_model=None)
def prospect_close(
    request: Request,
    prospect_id: PathId,
    reason: str = Form("no_response"),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        prospects_service.close(db, prospect_id, reason.strip() or "no_response", actor=actor_of(member))
        return "Prospect closed."

    return _prospect_action(request, db, prospect_id, act)


@router.post("/pipeline/prospects/{prospect_id}/reopen", response_model=None)
def prospect_reopen(
    request: Request,
    prospect_id: PathId,
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        prospects_service.reopen(db, prospect_id, actor=actor_of(member))
        p = db.get(Prospect_, prospect_id)
        co = db.get(Company_, p.company_id) if p is not None and p.company_id else None
        if co is not None:  # SMA-33: a reopened company is back in Prospects: New (the outreach path)
            co.pipeline_path = "outreach"
        return "Prospect reopened."

    return _prospect_action(request, db, prospect_id, act)


@router.post("/pipeline/prospects/{prospect_id}/tracked", response_model=None)
def prospect_tracked(
    request: Request,
    prospect_id: PathId,
    tracked: str = Form("true"),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    on = tracked.strip().lower() in ("true", "1", "on", "yes")

    def act() -> str:
        prospects_service.set_tracked(db, prospect_id, on, actor=actor_of(member))
        return "Now tracking this person." if on else "Stopped tracking this person."

    return _prospect_action(request, db, prospect_id, act)


@router.post("/pipeline/prospects/{prospect_id}/flag", response_model=None)
def prospect_flag(
    request: Request,
    prospect_id: PathId,
    kind: str = Form("no_follow_up"),
    on: str = Form("true"),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    if kind not in FLAGS:
        raise DomainError("bad_request", "That flag is not valid.", 400)
    turn_on = on.strip().lower() in ("true", "1", "on", "yes")

    def act() -> str:
        actor = actor_of(member)
        if turn_on:
            flags_service.set_flag(db, "prospect", prospect_id, kind, source="user", actor=actor)
        else:
            flags_service.clear_flag(db, "prospect", prospect_id, kind, actor=actor)
        if kind == "no_follow_up":
            return "Marked Do not follow up; open follow-ups cancelled." if turn_on else "Follow-ups allowed again."
        return "Flag set." if turn_on else "Flag cleared."

    return _prospect_action(request, db, prospect_id, act)


@router.post("/pipeline/prospects/{prospect_id}/edit", response_model=None)
def prospect_edit(
    request: Request,
    prospect_id: PathId,
    name: str = Form(""),
    company: str = Form(""),
    notes: str = Form(""),
    website: str | None = Form(None),
    company_linkedin_url: str | None = Form(None),
    linkedin_url: str | None = Form(None),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        if not name.strip():
            raise DomainError("prospect_invalid", "A prospect needs a name.", 400)
        extra = {k: opt_str(v) for k, v in (("website", website), ("company_linkedin_url", company_linkedin_url),
                                            ("linkedin_url", linkedin_url)) if v is not None}
        prospects_service.update(
            db, prospect_id, name=name.strip(), notes=opt_str(notes), company=opt_str(company), actor=actor_of(member), **extra
        )
        return "Details saved."

    return _prospect_action(request, db, prospect_id, act)


def _trait_ids(raw: list[str]) -> list[int]:
    out: list[int] = []
    for value in raw:
        number = opt_int(value, "characteristic")
        if number is not None:
            out.append(number)
    return out


def _set_traits(db: Session, entity_type: str, entity_id: int, raw: list[str], member: TeamMember | None) -> str:
    current = characteristics_service.set_for(db, entity_type, entity_id, _trait_ids(raw), actor=actor_of(member))
    return "Characteristics saved: " + (", ".join(c.name for c in current) if current else "none") + "."


@router.post("/pipeline/prospects/{prospect_id}/characteristics", response_model=None)
def prospect_characteristics(
    request: Request,
    prospect_id: PathId,
    characteristic_ids: list[str] = Form(default_factory=list),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    return _prospect_action(request, db, prospect_id, lambda: _set_traits(db, "prospect", prospect_id, characteristic_ids, member))


@router.post("/pipeline/prospects/{prospect_id}/contacts", response_model=None)
def prospect_add_contact(
    request: Request,
    prospect_id: PathId,
    full_name: str = Form(""),
    email: str = Form(""),
    phone: str = Form(""),
    title: str = Form(""),
    linkedin_url: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    back = f"/pipeline/prospects/{prospect_id}"

    def run() -> Response:
        view = prospects_service.add_contact(
            db, prospect_id, full_name=opt_str(full_name), email=opt_str(email), phone=opt_str(phone), title=opt_str(title),
            linkedin_url=opt_str(linkedin_url), actor=actor_of(member),
        )  # fmt: skip
        return crm_done(request, back, f"Added {view.full_name or view.email or 'the person'}.", view.model_dump(mode="json"))

    return crm_guard(request, back, run, db)


# ---------------------------------------------------------------------- notes (prospect / lead / client)
def _note(db: Session, subject_type: str, subject_id: int, body: str, member: TeamMember | None) -> None:
    text = body.strip()
    if not text:
        raise DomainError("note_invalid", "Write something before adding the note.", 400)
    timeline_service.add_note(db, subject_type=subject_type, subject_id=subject_id, body=text, actor=actor_of(member))


@router.post("/pipeline/prospects/{prospect_id}/note", response_model=None)
def prospect_note(
    request: Request,
    prospect_id: PathId,
    body: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        _note(db, "prospect", prospect_id, body, member)
        return "Note added."

    return _prospect_action(request, db, prospect_id, act)


@router.post("/pipeline/prospects/{prospect_id}/followup", response_model=None)
def prospect_followup(
    request: Request,
    prospect_id: PathId,
    due_on: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        due = parse_date(due_on, required=True, label="follow-up date")
        followups_service.add_custom(db, prospect_id=prospect_id, due_on=due, note=opt_str(note), actor=actor_of(member))  # type: ignore[arg-type]
        return "Follow-up added."

    return _prospect_action(request, db, prospect_id, act)


@router.post("/pipeline/prospects/{prospect_id}/contact", response_model=None)
def prospect_log_contact(
    request: Request,
    prospect_id: PathId,
    channel: str = Form(""),
    note: str = Form(""),
    contacted_on: str = Form(""),
    due_follow_up_1: str = Form(""),
    due_follow_up_2: str = Form(""),
    due_final_follow_up: str = Form(""),
    channel_follow_up_1: str = Form(""),
    channel_follow_up_2: str = Form(""),
    channel_final_follow_up: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    """Log the FIRST contact by hand (WhatsApp / LinkedIn / Email / Call): New -> Contacted + the three follow-ups."""

    def act() -> str:
        dues = {
            "follow_up_1": parse_date(due_follow_up_1, label="Follow-up 1 date"),
            "follow_up_2": parse_date(due_follow_up_2, label="Follow-up 2 date"),
            "final_follow_up": parse_date(due_final_follow_up, label="Final follow-up date"),
        }
        view = prospects_service.log_contact(
            db, prospect_id, channel=channel, note=opt_str(note), contacted_on=parse_date(contacted_on, label="contact date"),  # type: ignore[arg-type]
            due_dates=dues, actor=actor_of(member),
            channels={"follow_up_1": opt_str(channel_follow_up_1), "follow_up_2": opt_str(channel_follow_up_2),
                      "final_follow_up": opt_str(channel_final_follow_up)},
        )  # fmt: skip
        how = followups_service.CHANNEL_LABELS.get(channel.strip().lower(), channel)
        return f"Contact via {how} logged - {view.stage_label}; the three follow-ups are scheduled."

    return _prospect_action(request, db, prospect_id, act)


# ---------------------------------------------------------------------- follow-up log (q23) + assigned follow-ups (SMA-96)
def _member_id(raw: str) -> int | None:
    text = (raw or "").strip()
    if text and _id_of(text) is None:
        raise DomainError("followup_invalid", "Pick a team member from the list.", 400)
    return _id_of(text)


@router.post("/pipeline/prospects/{prospect_id}/followup-notes", response_model=None)
def add_followup_note(
    request: Request, prospect_id: PathId, text: str = Form(""), how: str = Form(""), happened_on: str = Form(""),
    contact_id: str = Form(""), next_followup: str = Form(""), remind_on: str = Form(""), remind_on_default: str = Form(""),
    remind_note: str = Form(""), next_assignee: str = Form(""), db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional), llm: LLMClient = Depends(get_llm),
) -> Response:
    """The follow-up form. With How picked the form's fields are saved as given (no AI); with How left blank one AI
    call structures the text (How / Date / Contact / Notes, + the next step if it mentions one). Any AI failure still
    saves the note as typed. SMA-96: "Create the next follow-up" (ticked, two days ahead) adds it as a follow-up."""
    from sales0.services.crm import followup_log

    def act() -> str:
        cid = contact_id.strip()
        if cid and _id_of(cid) is None:
            raise DomainError("followup_invalid", "Pick a person from the list.", 400)
        wanted = next_followup.strip() in ("1", "on", "true", "yes")
        day = parse_date(remind_on, label="next follow-up date") if wanted else None
        row = followup_log.add_note(
            db, llm, prospect_id, text, how=how or None, happened_on=parse_date(happened_on, label="follow-up date"),
            contact_id=_id_of(cid), remind_on=day, remind_note=remind_note if wanted else "",
            next_is_default=wanted and bool(remind_on_default) and remind_on.strip() == remind_on_default.strip(),
            next_assignee_member_id=_member_id(next_assignee) if wanted else None, next_followup=wanted, actor=actor_of(member),
        )  # fmt: skip
        msg = f"Follow-up logged ({followup_log.HOW_LABELS.get(row.how, 'Other')}, {row.happened_on.strftime('%d %b')})"
        if row.follow_up_id:
            from sales0.db.models import FollowUp

            msg += f"; next follow-up {db.get(FollowUp, row.follow_up_id).due_on.strftime('%d %b')}"
        if row.structured_by == "fallback":
            msg += " - saved as typed (the AI was unavailable)"
        return msg + "."

    return _prospect_action(request, db, prospect_id, act, member=member)


@router.post("/pipeline/prospects/{prospect_id}/followups", response_model=None)
def assign_followup(
    request: Request, prospect_id: PathId, due_on: str = Form(""), assignee: str = Form(""), contact_id: str = Form(""),
    channel: str = Form(""), note: str = Form(""), reviewer: str = Form(""), review_request: str = Form(""),
    db: Session = Depends(get_db), member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    """SMA-96: Assign a follow-up - who does it, with whom, how, when, notes; optionally reviewed by someone first."""

    def act() -> str:
        cid = contact_id.strip()
        if cid and _id_of(cid) is None:
            raise DomainError("followup_invalid", "Pick a person from the list.", 400)
        day = parse_date(due_on, required=True, label="follow-up date")
        fu = followups_service.add_custom(
            db, prospect_id=prospect_id, due_on=day, note=opt_str(note), actor=actor_of(member),  # type: ignore[arg-type]
            planned_channel=opt_str(channel), assignee_member_id=_member_id(assignee), contact_id=_id_of(cid),
            reviewer_member_id=_member_id(reviewer), review_request=review_request,
        )  # fmt: skip
        who = f" to {fu.assignee_name}" if fu.assignee_name else ""
        rev = f"; review asked of {fu.reviewer_name}" if fu.review_status == "requested" else ""
        return f"Follow-up assigned{who} for {fu.due_on:%d %b}{rev}."

    return _prospect_action(request, db, prospect_id, act, member=member)


@router.post("/pipeline/followups/{follow_up_id}/assign", response_model=None)
def followup_assign(
    request: Request, follow_up_id: PathId, assignee: str = Form(""), next: str = Form(""),  # noqa: A002
    db: Session = Depends(get_db), member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    next_url = _safe_next(next)

    def run() -> Response:
        who = _member_id(assignee)
        if who is None:
            raise DomainError("followup_invalid", "Pick a team member from the list.", 400)
        fu = followups_service.assign(db, follow_up_id, who, actor=actor_of(member))
        return _followup_response(request, db, fu, f"Follow-up assigned to {fu.assignee_name}.", next_url)

    return crm_guard(request, next_url or "/pipeline", run, db)


@router.post("/pipeline/followups/{follow_up_id}/review-request", response_model=None)
def followup_review_request(
    request: Request, follow_up_id: PathId, reviewer: str = Form(""), review_request: str = Form(""),
    next: str = Form(""), db: Session = Depends(get_db),  # noqa: A002
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    next_url = _safe_next(next)

    def run() -> Response:
        who = _member_id(reviewer)
        if who is None:
            raise DomainError("followup_invalid", "Pick who should review it.", 400)
        fu = followups_service.request_review(db, follow_up_id, who, review_request, actor=actor_of(member))
        return _followup_response(request, db, fu, f"Review asked of {fu.reviewer_name}.", next_url)

    return crm_guard(request, next_url or "/pipeline", run, db)


@router.post("/pipeline/followups/{follow_up_id}/review", response_model=None)
def followup_review(
    request: Request, follow_up_id: PathId, decision: str = Form(""), note: str = Form(""), next: str = Form(""),  # noqa: A002
    db: Session = Depends(get_db), member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    next_url = _safe_next(next)

    def run() -> Response:
        fu = followups_service.review(db, follow_up_id, decision, note, actor=actor_of(member))
        msg = "Approved - only the sent date is left to log." if fu.review_status == "approved" else "Sent back with your changes."
        return _followup_response(request, db, fu, msg, next_url)

    return crm_guard(request, next_url or "/pipeline", run, db)


# ---------------------------------------------------------------------- follow-up done / snooze
def _followup_response(request: Request, db: Session, fu: Any, message: str, next_url: str | None) -> Response:
    if wants_json(request):
        return _json(fu)
    if fu.prospect_id:
        back = next_url or _company_url(db, fu.prospect_id)
    else:
        from sales0.db.models import Lead

        row = db.get(Lead, fu.lead_id)
        cid = (row.company_id or db.scalar(select_(Prospect_.company_id).where(Prospect_.id == row.prospect_id))) if row else None
        back = next_url or (f"/companies/{cid}" if cid else "/pipeline")
    if not is_htmx(request):
        return flash_redirect(back, message)
    parts: list[tuple[str, dict[str, Any]]] = []
    if fu.prospect_id:
        parts += _prospect_parts(db, fu.prospect_id, get_acting_member_optional(request, db))[1]
        return _fragments(request, parts, message)
    return crm_done(request, back, message)


@router.post("/pipeline/followups/{follow_up_id}/done", response_model=None)
def followup_done(
    request: Request,
    follow_up_id: PathId,
    note: str = Form(""),
    channel: str = Form(""),
    done_on: str = Form(""),
    next: str = Form(""),  # noqa: A002
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    next_url = _safe_next(next)

    def run() -> Response:
        fu = followups_service.complete(db, follow_up_id, actor=actor_of(member), note=opt_str(note), channel=opt_str(channel),
                                        done_on=parse_date(done_on, label="sent date"))  # type: ignore[arg-type]
        how = f" via {fu.channel_label}" if fu.channel_label else ""
        return _followup_response(request, db, fu, f"Follow-up done{how}.", next_url)

    return crm_guard(request, next_url or "/pipeline", run, db)


@router.post("/pipeline/followups/{follow_up_id}/snooze", response_model=None)
def followup_snooze(
    request: Request,
    follow_up_id: PathId,
    due_on: str = Form(""),
    next: str = Form(""),  # noqa: A002
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    next_url = _safe_next(next)

    def run() -> Response:
        due = parse_date(due_on, required=True, label="snooze date")
        fu = followups_service.snooze(db, follow_up_id, due, actor=actor_of(member))  # type: ignore[arg-type]
        return _followup_response(request, db, fu, f"Snoozed until {due:%d %b}.", next_url)  # type: ignore[union-attr]

    return crm_guard(request, next_url or "/pipeline", run, db)


# ---------------------------------------------------------------------- planned channel + AI-drafted follow-up emails (E2)
@router.post("/pipeline/followups/{follow_up_id}/channel", response_model=None)
def followup_channel(
    request: Request,
    follow_up_id: PathId,
    channel: str = Form(""),
    next: str = Form(""),  # noqa: A002
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    """Change HOW a follow-up is planned to be done (WhatsApp / LinkedIn / Email / Call); only Email ones get AI drafts."""
    next_url = _safe_next(next)

    def run() -> Response:
        fu = followups_service.set_planned_channel(db, follow_up_id, channel, actor=actor_of(member))
        return _followup_response(request, db, fu, f"{fu.kind_label} will be done via {fu.planned_channel_label}.", next_url)

    return crm_guard(request, next_url or "/pipeline", run, db)


def _llm_fatal(db: Session, exc: Exception) -> DomainError:
    db.commit()  # keep the error llm_calls row
    return DomainError("llm_unavailable", f"The AI service refused the request ({type(exc).__name__}) - check the API key and model in .env.", 502)


@router.post("/pipeline/followups/{follow_up_id}/draft", response_model=None)
def followup_draft(
    request: Request,
    follow_up_id: PathId,
    next: str = Form(""),  # noqa: A002
    db: Session = Depends(get_db),
    member: TeamMember = Depends(get_acting_member),
    llm: LLMClient = Depends(get_llm),
) -> Response:
    """The per-follow-up "Draft email" button: ONE Haiku call -> a draft in the outbox. Nothing is approved or sent."""
    from sales0.db.models import FollowUp

    back = _safe_back(next, "/pipeline")

    def run() -> Response:
        f = db.get(FollowUp, follow_up_id)
        if f is None:
            raise DomainError("not_found", "That follow-up no longer exists.", 404)
        try:
            msg = followup_drafts_service.draft_follow_up(db, llm, follow_up_id, member)
        except (LLMAuthError, LLMModelNotFound) as exc:
            raise _llm_fatal(db, exc) from exc
        url = f"/outreach/messages/{msg.id}"
        if wants_json(request):
            return envelope_ok({"message_id": msg.id, "url": url}, 201)
        return crm_done(request, url, "Follow-up draft written - review it, then approve it. Nothing is sent until you do.")

    return crm_guard(request, back, run, db)


@router.post("/pipeline/followups/draft-due", response_model=None)
def followups_draft_due(
    request: Request,
    next: str = Form(""),  # noqa: A002
    prospect_id: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember = Depends(get_acting_member),
    llm: LLMClient = Depends(get_llm),
) -> Response:
    """"Draft due follow-ups": drafts for the due Email follow-ups, at most SALES0_FOLLOWUP_DRAFT_BATCH per click (click
    again for the rest). Skipped ones (replied, unsubscribed, ...) are counted with their reasons in the flash."""
    back = _safe_back(next, "/outreach")

    def run() -> Response:
        try:
            result = followup_drafts_service.draft_due(db, llm, member, prospect_id=opt_int(prospect_id, "prospect"))
        except (LLMAuthError, LLMModelNotFound) as exc:
            raise _llm_fatal(db, exc) from exc
        if wants_json(request):
            return envelope_ok({
                "drafted": result.drafted, "skipped": result.skipped, "failed": result.failed, "remaining": result.remaining,
                "stopped": result.stopped,
                "outcomes": [{"follow_up_id": o.follow_up_id, "prospect": o.prospect_name, "status": o.status, "reason": o.reason,
                              "message_id": o.message_id} for o in result.outcomes],
            })
        return crm_done(request, back, result.summary())

    return crm_guard(request, back, run, db)


@router.post("/pipeline/research/pending", response_model=None)
def research_pending(
    request: Request,
    next: str = Form(""),  # noqa: A002
    db: Session = Depends(get_db),
    member: TeamMember = Depends(get_acting_member),
    llm: LLMClient = Depends(get_llm),
) -> Response:
    """"Research active enquiries": researches every active enquiry's company, the enquiry and its people where research
    is missing or out of date (hosted: until the action budget, then "click again"). A newest version a person edited is
    left alone."""
    back = _safe_back(next, "/pipeline")

    def run() -> Response:
        try:
            result = research_auto.run_pending(db, llm, actor=actor_of(member), trigger="bulk")
        except (LLMAuthError, LLMModelNotFound) as exc:
            raise _llm_fatal(db, exc) from exc
        if wants_json(request):
            return envelope_ok({
                "researched": result.researched, "failed": result.failed, "remaining": result.remaining, "stopped": result.stopped,
                "outcomes": [{"prospect_id": o.prospect_id, "prospect": o.name, "status": o.status, "reason": o.reason,
                              "version": o.version} for o in result.outcomes],
            })
        return crm_done(request, back, result.summary())

    return crm_guard(request, back, run, db)


def _lead_action(request: Request, db: Session, lead_id: PathId, action: Callable[[], str], *, next_url: str | None = None) -> Response:
    from sales0.db.models import Lead

    row = db.get(Lead, lead_id)
    cid = (row.company_id or db.scalar(select_(Prospect_.company_id).where(Prospect_.id == row.prospect_id))) if row else None
    back = next_url or (f"/companies/{cid}" if cid else "/pipeline")

    def run() -> Response:
        message = action()
        if wants_json(request):
            return _json(leads_service.get_lead(db, lead_id))
        return crm_done(request, back, message)

    return crm_guard(request, back, run, db)


@router.post("/pipeline/leads/{lead_id}/stage", response_model=None)
def lead_stage(
    request: Request,
    lead_id: PathId,
    stage: str = Form(""),
    proposal_sent_on: str = Form(""),
    meeting_at: str = Form(""),
    value_estimate: str = Form(""),
    outcome_note: str = Form(""),
    next: str = Form(""),  # noqa: A002
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        view = leads_service.move_stage(
            db, lead_id, stage, proposal_sent_on=parse_date(proposal_sent_on, label="proposal date"),
            meeting_at=parse_local_datetime(meeting_at), value_estimate=opt_int(value_estimate, "value"),
            outcome_note=opt_str(outcome_note), actor=actor_of(member),
        )  # fmt: skip
        return f"Lead is now {view.stage_label}."

    return _lead_action(request, db, lead_id, act, next_url=_safe_next(next))


@router.post("/pipeline/leads/{lead_id}/characteristics", response_model=None)
def lead_characteristics(
    request: Request,
    lead_id: PathId,
    characteristic_ids: list[str] = Form(default_factory=list),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    return _lead_action(request, db, lead_id, lambda: _set_traits(db, "lead", lead_id, characteristic_ids, member))


@router.post("/pipeline/leads/{lead_id}/note", response_model=None)
def lead_note(
    request: Request,
    lead_id: PathId,
    body: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        _note(db, "lead", lead_id, body, member)
        return "Note added."

    return _lead_action(request, db, lead_id, act)


@router.post("/pipeline/leads/{lead_id}/followup", response_model=None)
def lead_followup(
    request: Request,
    lead_id: PathId,
    due_on: str = Form(""),
    note: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        due = parse_date(due_on, required=True, label="follow-up date")
        followups_service.add_custom(db, lead_id=lead_id, due_on=due, note=opt_str(note), actor=actor_of(member))  # type: ignore[arg-type]
        return "Follow-up added."

    return _lead_action(request, db, lead_id, act)


def _client_action(request: Request, db: Session, client_id: PathId, action: Callable[[], str]) -> Response:
    from sales0.db.models import Client

    row = db.get(Client, client_id)
    back = f"/companies/{row.company_id}" if row is not None and row.company_id else "/pipeline"

    def run() -> Response:
        message = action()
        if wants_json(request):
            return _json(clients_service.get_client(db, client_id))
        return crm_done(request, back, message)

    return crm_guard(request, back, run, db)


@router.post("/pipeline/clients", response_model=None)
def create_client(
    request: Request,
    name: str = Form(""),
    company: str = Form(""),
    started_on: str = Form(""),
    notes: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def run() -> Response:
        if not name.strip():
            raise DomainError("client_invalid", "A customer needs a name.", 400)
        view = clients_service.create_legacy(
            db, name=name.strip(), company=opt_str(company), started_on=parse_date(started_on, label="start date"),
            notes=opt_str(notes), actor=actor_of(member),
        )  # fmt: skip
        if wants_json(request):
            return envelope_ok(view.model_dump(mode="json"), 201)
        return crm_done(request, f"/companies/{view.company_id}" if view.company_id else "/pipeline?tab=clients",
                        f"Added customer {view.name}.")

    return crm_guard(request, "/pipeline?tab=clients", run, db)


@router.post("/pipeline/clients/{client_id}", response_model=None)
def update_client(
    request: Request,
    client_id: PathId,
    name: str = Form(""),
    notes: str = Form(""),
    status: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        if not name.strip():
            raise DomainError("client_invalid", "A customer needs a name.", 400)
        clients_service.update_client(
            db, client_id, name=name.strip(), notes=opt_str(notes), status=status or "active", actor=actor_of(member)
        )
        return "Customer saved."

    return _client_action(request, db, client_id, act)


@router.post("/pipeline/clients/{client_id}/characteristics", response_model=None)
def client_characteristics(
    request: Request,
    client_id: PathId,
    characteristic_ids: list[str] = Form(default_factory=list),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    return _client_action(request, db, client_id, lambda: _set_traits(db, "client", client_id, characteristic_ids, member))


@router.post("/pipeline/clients/{client_id}/note", response_model=None)
def client_note(
    request: Request,
    client_id: PathId,
    body: str = Form(""),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    def act() -> str:
        _note(db, "client", client_id, body, member)
        return "Note added."

    return _client_action(request, db, client_id, act)
