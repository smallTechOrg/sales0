"""Setup page (slice F): LinkedIn connection card, keywords, offerings, safety limits."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import ValidationError
from sqlalchemy.orm import Session

from sales0.config import get_settings
from sales0.db.engine import get_db
from sales0.db.models import TeamMember
from sales0.errors import DomainError
from sales0.jobs.runner import get_runner
from sales0.services import keywords as keywords_service
from sales0.services import linkedin_accounts as accounts_service
from sales0.services import offerings as offerings_service
from sales0.services import session as session_service
from sales0.services.linkedin_accounts import LinkedInAccountView
from sales0.services.views import OfferingInput, OfferingView, SessionStatusView
from sales0.web import cookies
from sales0.web.acting import clear_flash, get_acting_member_optional, pop_flash, require_admin
from sales0.web.context import PathId
from sales0.web.context import flash_redirect, hosted_worker, is_htmx, redirect, render_html, render_page, toast_html
from sales0.web.envelope import ok, wants_json
from sales0.web.offering_filter import COOKIE_MAX_AGE as OFFERING_COOKIE_MAX_AGE
from sales0.web.offering_filter import COOKIE_NAME as OFFERING_COOKIE_NAME

router = APIRouter()

OFFERING_INVALID = "Offering name (1–80) and group (1–60) are required."


# ---------------------------------------------------------------------- helpers
def _status_key(session: SessionStatusView) -> str:
    return f"{session.status}:{session.busy_action or ''}"


def _safety_caps(session: SessionStatusView) -> list[tuple[str, str]]:
    s = get_settings()
    return [
        ("Keywords per run", f"{s.scrape_max_keywords_per_run}"),
        ("Posts per keyword", f"{s.scrape_max_posts_per_keyword}"),
        ("Posts scanned per day", f"{s.scrape_max_posts_per_day}"),
        ("Runs per day", f"{s.scrape_max_runs_per_day}"),
        ("Delay between page actions", f"{s.scrape_delay_min_s:g}–{s.scrape_delay_max_s:g} s (random)"),
        ("Pause between keywords", f"{s.scrape_keyword_pause_min_s:g}–{s.scrape_keyword_pause_max_s:g} s (random)"),
        ("Scrolls per keyword", f"{s.scrape_max_scrolls}"),
        ("Search order", "Latest first" if s.scrape_sort == "latest" else "Most relevant first"),
        ("Post date filters (one pass each)", ", ".join(s.scrape_date_filters)),
        ("Posts triaged at once", f"{s.triage_concurrency}"),
        ("Connect waits for login", f"{s.linkedin_connect_timeout_s} s"),
        ("Browser", session.browser_label),
        ("Runs", "hidden (headless)"),
        ("Cool-down after rate limit / captcha", f"{s.safety_cooldown_min} min"),
        ("Cool-down after checkpoint / logout", f"{s.safety_cooldown_checkpoint_min} min"),
    ]


def _offerings_ctx(db: Session) -> dict:
    """Offerings (inactive ones included, so they can be switched back on) grouped by group name, keeping the service's order (groups shown once)."""
    groups: dict[str, list[OfferingView]] = {}
    for offering in offerings_service.list_offerings(db, include_inactive=True):
        groups.setdefault(offering.group_name, []).append(offering)
    return {
        "offering_groups": list(groups.items()),
        "group_names": offerings_service.list_group_names(db),
    }


def _find_offering(db: Session, offering_id: PathId) -> OfferingView:
    for offering in offerings_service.list_offerings(db, include_inactive=True):
        if offering.id == offering_id:
            return offering
    raise DomainError("not_found", "That item no longer exists — refresh the page.", 404)


def _offering_input(name: str, group_name: str, description: str) -> OfferingInput:
    try:
        return OfferingInput(name=name.strip(), group_name=group_name.strip(), description=description.strip())
    except ValidationError as exc:
        raise DomainError("offering_invalid", OFFERING_INVALID, 400) from exc


def _html(*parts: str, headers: dict[str, str] | None = None) -> HTMLResponse:
    return HTMLResponse("".join(parts), headers=headers)


def _default_scraper0(db: Session) -> LinkedInAccountView | None:
    """SMA-187 P4: the default account's view when it reads through scraper0 (the connection card then renders no
    Connect / Re-check: "Check scraper0" on its accounts row replaces them), else None."""
    view = accounts_service.account_view(db, accounts_service.default_account_id(db))
    return view if view.read_backend == "scraper0" else None


def _linkedin_card(request: Request, db: Session, session: SessionStatusView, *, changed: bool) -> HTMLResponse:
    html = render_html(request, "setup/_linkedin_card.html", {"session": session, "default_scraper0": _default_scraper0(db)})
    return _html(html, headers={"HX-Trigger": "session-changed"} if changed else None)


def _accounts_ctx(db: Session, *, notice: str | None = None, error: str | None = None) -> dict:
    return {
        "accounts": accounts_service.list_accounts(db),
        "account_busy": get_runner().busy(),
        "accounts_notice": notice,
        "accounts_error": error,
        "fixture_mode": get_settings().linkedin_mode == "fixture",
        "scraper0_configured": get_settings().scraper0_configured,  # SMA-187 P4: offer "Reads through" scraper0
        # Hosted: the card is shown next to the laptop worker card only for switching accounts to / from scraper0;
        # the in-process browser actions (Connect, Re-check, paste cookie) are hidden there.
        "hosted": get_settings().is_hosted,
    }


def _accounts_card(
    request: Request, db: Session, *, notice: str | None = None, error: str | None = None, changed: bool = True
) -> HTMLResponse:
    """The card (+ a toast). ``changed`` sends ``session-changed`` (header light, main card); the refresh GET
    must not, or the card's own ``session-changed`` listener would loop."""
    html = render_html(request, "setup/_linkedin_accounts.html", _accounts_ctx(db, error=error))
    return _html(html, toast_html(notice) if notice else "", headers={"HX-Trigger": "session-changed"} if changed else None)


OWN_GROUP = "Your keywords"


def _keywords_ctx(db: Session) -> dict:
    """Keywords grouped for the Setup card: one group per offering name (suggested phrases),
    then any other group, then "Your keywords" (no group). Empty groups are not shown."""
    rows = keywords_service.list_keywords(db)
    by_group: dict[str, list] = {}
    for keyword in rows:
        by_group.setdefault(keyword.group_name or OWN_GROUP, []).append(keyword)
    all_offerings = offerings_service.list_offerings(db, include_inactive=True)
    offering_names = [o.name for o in all_offerings]
    inactive_names = {o.name for o in all_offerings if not o.active}
    order = [n for n in offering_names if n in by_group]
    order += [n for n in by_group if n not in order and n != OWN_GROUP]
    if OWN_GROUP in by_group:
        order.append(OWN_GROUP)
    groups = [
        {
            "name": name,
            "keywords": by_group[name],
            "scanned": sum(k.scanned_total for k in by_group[name]),
            "relevant": sum(k.relevant_total for k in by_group[name]),
            "offering_off": name in inactive_names,
        }
        for name in order
    ]
    group_choices = list(dict.fromkeys(offering_names + [g for g in by_group if g != OWN_GROUP]))
    return {"keywords": rows, "keyword_groups": groups, "keyword_group_choices": group_choices, "own_group": OWN_GROUP}


def _keyword_list_html(request: Request, db: Session) -> str:
    return render_html(request, "setup/_keyword_list.html", _keywords_ctx(db))


def _keyword_row_html(request: Request, db: Session, keyword) -> str:  # noqa: ANN001
    return render_html(
        request, "setup/_keyword_row.html", {"keyword": keyword, **{k: v for k, v in _keywords_ctx(db).items() if k != "keywords"}}
    )


def _offering_list_html(request: Request, db: Session) -> str:
    """The list plus the Merge card out of band, so the merge checkboxes always match the catalogue."""
    ctx = _offerings_ctx(db)
    return render_html(request, "setup/_offering_list.html", ctx) + render_html(
        request, "setup/_offering_merge.html", {**ctx, "oob": True}
    )


# ---------------------------------------------------------------------- page
@router.get("/setup", response_class=HTMLResponse)
def setup_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    session = session_service.session_status(db)
    return render_page(
        request,
        db,
        "setup/page.html",
        {
            "session": session,
            "default_scraper0": _default_scraper0(db),
            "worker": hosted_worker(db),
            "public_url": get_settings().public_url,
            **_accounts_ctx(db),
            **_keywords_ctx(db),
            "caps": _safety_caps(session),
            **_offerings_ctx(db),
        },
    )


# ---------------------------------------------------------------------- offerings section
@router.get("/setup/offerings", response_class=HTMLResponse)
def offerings_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Setup > Offerings: the catalogue by group (rename / reorder groups, add / edit / switch off offerings)."""
    flash = pop_flash(request)
    response = render_page(request, db, "setup/offerings.html", {**_offerings_ctx(db), "flash": flash})
    if flash:
        clear_flash(response)
    return response


@router.post("/setup/offering-groups/{group_id}", response_model=None, dependencies=[Depends(require_admin)])
def rename_offering_group(request: Request, group_id: PathId, name: str = Form(""), db: Session = Depends(get_db)) -> Response:
    new = offerings_service.rename_group(db, group_id, name)
    if not is_htmx(request):
        return redirect("/setup/offerings")
    return _html(_offering_list_html(request, db), toast_html(f"Group renamed to '{new}'."))


@router.post("/setup/offering-groups/{group_id}/move", response_model=None, dependencies=[Depends(require_admin)])
def move_offering_group(request: Request, group_id: PathId, direction: str = Form("up"), db: Session = Depends(get_db)) -> Response:
    offerings_service.move_group(db, group_id, "down" if direction == "down" else "up")
    if not is_htmx(request):
        return redirect("/setup/offerings")
    return _html(_offering_list_html(request, db))


# ---------------------------------------------------------------------- keywords
@router.post("/setup/keywords", response_model=None, dependencies=[Depends(require_admin)])
def add_keyword(
    request: Request, text: str = Form(""), offering_id: str = Form(""), db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    keyword = keywords_service.add_keyword(
        db, text, actor_user_id=member.id if member else None,
        offering_id=int(offering_id) if offering_id.strip().isdigit() else None,
    )
    if not is_htmx(request):
        return redirect("/setup")
    return _html(_keyword_list_html(request, db), toast_html(f"Added keyword '{keyword.text}'."))


@router.post("/setup/keywords/{keyword_id}/delete", response_model=None, dependencies=[Depends(require_admin)])
def remove_keyword(request: Request, keyword_id: PathId, db: Session = Depends(get_db)) -> Response:
    keywords_service.remove_keyword(db, keyword_id)
    if not is_htmx(request):
        return redirect("/setup")
    return _html(_keyword_list_html(request, db), toast_html("Keyword removed. Its run history is kept."))


@router.post("/setup/keywords/{keyword_id}/toggle", response_model=None, dependencies=[Depends(require_admin)])
def toggle_keyword(
    request: Request, keyword_id: PathId, active: str = Form("true"), db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    keyword = keywords_service.set_keyword_active(
        db, keyword_id, active.strip().lower() in {"true", "1", "on", "yes"}, actor_user_id=member.id if member else None
    )
    if not is_htmx(request):
        return redirect("/setup")
    return _html(_keyword_row_html(request, db, keyword))


@router.post("/setup/keywords/suggested", response_model=None, dependencies=[Depends(require_admin)])
def add_suggested_keywords(request: Request, db: Session = Depends(get_db)) -> Response:
    result = keywords_service.seed_suggested(db)
    if not is_htmx(request):
        return redirect("/setup")
    return _html(
        _keyword_list_html(request, db), toast_html(f"Added {result.added} · {result.already_present} already present")
    )


@router.post("/setup/keywords/{keyword_id}/edit", response_model=None, dependencies=[Depends(require_admin)])
def edit_keyword(
    request: Request,
    keyword_id: PathId,
    text: str = Form(""),
    group_name: str | None = Form(None),
    db: Session = Depends(get_db),
    member: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    # An absent (or blank, which FastAPI reads as absent) group_name keeps the group (the service's
    # UNSET default); "none" = "Your keywords" (no group), as for the offering select.
    kwargs = {}
    if group_name is not None and group_name.strip():
        kwargs["group_name"] = None if group_name.strip().lower() == "none" else group_name.strip()
    keyword = keywords_service.update_keyword(
        db, keyword_id, text, actor_user_id=member.id if member else None, **kwargs
    )
    if not is_htmx(request):
        return redirect("/setup")
    # The group may have changed, so the whole grouped list is re-rendered.
    return _html(_keyword_list_html(request, db), toast_html(f"Saved keyword '{keyword.text}'."))


# ---------------------------------------------------------------------- offerings
# SMA-139 merge routes come before /setup/offerings/{offering_id} so "merge" is never read as an id.
def _merge_form(offering_ids: list[str], target: str, new_name: str, new_group: str, new_description: str) -> dict:
    return {
        "offering_ids": [str(v).strip() for v in offering_ids if str(v).strip()],
        "target": target.strip(),
        "new_name": new_name.strip(),
        "new_group": new_group.strip(),
        "new_description": new_description.strip(),
    }


def _plural(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _merge_message(result: offerings_service.MergeResult) -> str:
    target = result.target.name if result.target is not None else ""
    rules = _plural(result.rules_moved, "rule", "rules")
    if result.rules_dropped:
        rules += f" ({_plural(result.rules_dropped, 'duplicate', 'duplicates')} dropped)"
    tags = _plural(result.company_tags_moved, "company tag", "company tags")
    if result.company_tags_dropped:
        tags += f" ({_plural(result.company_tags_dropped, 'duplicate', 'duplicates')} dropped)"
    return (
        f"Merged {', '.join(result.merged_names)} into {target}: {_plural(result.enquiries, 'enquiry', 'enquiries')}, "
        f"{_plural(result.keywords, 'keyword', 'keywords')}, {rules}, {tags}, "
        f"{_plural(result.templates, 'template', 'templates')}, {_plural(result.decks, 'deck', 'decks')} moved."
    )


def _plain_form_error(request: Request, db: Session, exc: DomainError) -> Response:
    """A plain (no-JS) form gets the refusal as a red flash on Setup > Offerings; htmx / JSON get toast / envelope."""
    if wants_json(request) or is_htmx(request):
        raise exc
    db.rollback()
    return flash_redirect("/setup/offerings", exc.message, "error")


@router.post("/setup/offerings/merge/preview", response_model=None, dependencies=[Depends(require_admin)])
def preview_offering_merge(
    request: Request,
    offering_ids: list[str] = Form(default_factory=list),
    target: str = Form(""),
    new_name: str = Form(""),
    new_group: str = Form(""),
    new_description: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    """The confirm step: validates and counts what would move. Changes nothing."""
    form = _merge_form(offering_ids, target, new_name, new_group, new_description)
    try:
        preview = offerings_service.merge_preview(
            db, form["offering_ids"], form["target"],
            new_name=form["new_name"], new_group=form["new_group"], new_description=form["new_description"],
        )
    except DomainError as exc:
        return _plain_form_error(request, db, exc)
    if wants_json(request):
        return ok(preview)
    if is_htmx(request):
        return _html(render_html(request, "setup/_offering_merge_confirm.html", {"preview": preview, "merge_form": form}))
    return render_page(request, db, "setup/offerings.html",
                       {**_offerings_ctx(db), "merge_preview": preview, "merge_form": form, "merge_open": True})


@router.post("/setup/offerings/merge", response_model=None)
def merge_offerings(
    request: Request,
    offering_ids: list[str] = Form(default_factory=list),
    target: str = Form(""),
    new_name: str = Form(""),
    new_group: str = Form(""),
    new_description: str = Form(""),
    confirm: str = Form(""),
    admin: TeamMember = Depends(require_admin),
    db: Session = Depends(get_db),
) -> Response:
    """Merge the ticked offerings (one transaction). Refused without ``confirm=1`` (the Review step's Merge button)."""
    if confirm.strip() != "1":
        raise DomainError("confirm_required", "Review the merge first, then press Merge to confirm it.", 400)
    form = _merge_form(offering_ids, target, new_name, new_group, new_description)
    try:
        result = offerings_service.merge_offerings(
            db, form["offering_ids"], form["target"],
            new_name=form["new_name"], new_group=form["new_group"], new_description=form["new_description"],
            actor_member_id=admin.id,
        )
    except DomainError as exc:
        return _plain_form_error(request, db, exc)
    message = _merge_message(result)
    response: Response
    if wants_json(request):
        response = ok(result.as_dict())
    elif is_htmx(request):
        response = _html(_offering_list_html(request, db), toast_html(message))
    else:
        response = flash_redirect("/setup/offerings", message)
    # The admin's own global offering filter follows the merge (other members' stale cookies are ignored anyway).
    if result.target is not None and request.cookies.get(OFFERING_COOKIE_NAME, "").strip() in {str(i) for i in result.source_ids}:
        cookies.set_cookie(response, OFFERING_COOKIE_NAME, str(result.target.id), request, max_age=OFFERING_COOKIE_MAX_AGE)
    return response


@router.post("/setup/offerings", response_model=None, dependencies=[Depends(require_admin)])
def create_offering(
    request: Request,
    name: str = Form(""),
    group_name: str = Form(""),
    description: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    offering = offerings_service.create_offering(db, _offering_input(name, group_name, description))
    if not is_htmx(request):
        return redirect("/setup")
    return _html(_offering_list_html(request, db), toast_html(f"Added offering '{offering.name}' to {offering.group_name}."))


@router.get("/setup/offerings/{offering_id}/edit", response_class=HTMLResponse)
def edit_offering(request: Request, offering_id: PathId, db: Session = Depends(get_db)) -> HTMLResponse:
    offering = _find_offering(db, offering_id)
    return _html(
        render_html(
            request,
            "setup/_offering_edit_row.html",
            {"offering": offering, "group_names": offerings_service.list_group_names(db)},
        )
    )


@router.post("/setup/offerings/{offering_id}", response_model=None, dependencies=[Depends(require_admin)])
def update_offering(
    request: Request,
    offering_id: PathId,
    name: str = Form(""),
    group_name: str = Form(""),
    description: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    offering = offerings_service.update_offering(db, offering_id, _offering_input(name, group_name, description))
    if not is_htmx(request):
        return redirect("/setup")
    return _html(_offering_list_html(request, db), toast_html(f"Saved '{offering.name}'."))


@router.post("/setup/offerings/{offering_id}/toggle", response_model=None, dependencies=[Depends(require_admin)])
def toggle_offering(request: Request, offering_id: PathId, active: str = Form("true"), db: Session = Depends(get_db)) -> Response:
    on = active.strip().lower() in {"true", "1", "on", "yes"}
    offering = offerings_service.set_offering_active(db, offering_id, on)
    if not is_htmx(request):
        return redirect("/setup")
    message = (
        f"'{offering.name}' is on — triage can match it and its keywords are searched."
        if on
        else f"'{offering.name}' is off — hidden from triage and the inbox selects, and its keywords are skipped in runs."
    )
    return _html(
        _offering_list_html(request, db), toast_html(message),
        render_html(request, "setup/_keyword_list.html", {**_keywords_ctx(db), "oob": True}),
    )


@router.post("/setup/offerings/{offering_id}/delete", response_model=None, dependencies=[Depends(require_admin)])
def delete_offering(request: Request, offering_id: PathId, db: Session = Depends(get_db)) -> Response:
    offering = _find_offering(db, offering_id)
    result = offerings_service.delete_offering(db, offering_id)
    if result == "deactivated":
        uses = offering.enquiry_count
        noun = "enquiry" if uses == 1 else "enquiries"
        message = f"'{offering.name}' deactivated — still used by {uses} {noun}. It is hidden from triage and the inbox selects."
    else:
        message = f"Deleted '{offering.name}'."
    if not is_htmx(request):
        return redirect("/setup")
    return _html(_offering_list_html(request, db), toast_html(message))


# ---------------------------------------------------------------------- LinkedIn
@router.post("/setup/linkedin/connect", response_model=None, dependencies=[Depends(require_admin)])
def connect_linkedin(request: Request, db: Session = Depends(get_db)) -> Response:
    session = session_service.start_connect(db)
    if not is_htmx(request):
        return redirect("/setup")
    return _linkedin_card(request, db, session, changed=True)


@router.post("/setup/linkedin/connect/cancel", response_model=None, dependencies=[Depends(require_admin)])
def cancel_connect(request: Request, db: Session = Depends(get_db)) -> Response:
    get_runner().cancel_connect()
    if not is_htmx(request):
        return redirect("/setup")
    return _linkedin_card(request, db, session_service.session_status(db), changed=True)


@router.post("/setup/linkedin/check", response_model=None, dependencies=[Depends(require_admin)])
def check_linkedin(request: Request, db: Session = Depends(get_db)) -> Response:
    session = session_service.start_check(db)
    if not is_htmx(request):
        return redirect("/setup")
    return _linkedin_card(request, db, session, changed=True)


@router.get("/setup/worker", response_class=HTMLResponse)
def worker_card(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Hosted: the laptop-worker card (polled so 'online' / 'last seen' stay current)."""
    worker = hosted_worker(db)
    if worker is None:
        raise DomainError("not_found", "That item no longer exists - refresh the page.", 404)
    session = session_service.session_status(db)
    return HTMLResponse(
        render_html(request, "setup/_worker_card.html", {"worker": worker, "session": session, "public_url": get_settings().public_url})
    )


@router.get("/setup/linkedin/status", response_class=HTMLResponse)
def linkedin_status(request: Request, prev: str = "", db: Session = Depends(get_db)) -> HTMLResponse:
    session = session_service.session_status(db)
    return _linkedin_card(request, db, session, changed=bool(prev) and prev != _status_key(session))


# ---------------------------------------------------------------------- LinkedIn accounts
def _accounts_response(request: Request, db: Session, notice: str | None = None) -> Response:
    if not is_htmx(request):
        return redirect("/setup")
    return _accounts_card(request, db, notice=notice)


@router.get("/setup/linkedin/accounts", response_class=HTMLResponse)
def linkedin_accounts_list(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return _accounts_card(request, db, changed=False)


@router.post("/setup/linkedin/accounts", response_model=None, dependencies=[Depends(require_admin)])
def add_linkedin_account(
    request: Request,
    label: str = Form(""),
    db: Session = Depends(get_db),
    admin: TeamMember | None = Depends(require_admin),
) -> Response:
    account = accounts_service.add_account(db, label, owner_member_id=admin.id if admin else None)
    how = "press Connect to open its Chrome window" if account.backend == "folder" else "paste its li_at cookie below"
    return _accounts_response(request, db, f"Added '{account.label}' - {how}.")


@router.post("/setup/linkedin/accounts/{account_id}/rename", response_model=None, dependencies=[Depends(require_admin)])
def rename_linkedin_account(
    request: Request, account_id: PathId, label: str = Form(""), db: Session = Depends(get_db)
) -> Response:
    account = accounts_service.rename_account(db, account_id, label)
    return _accounts_response(request, db, f"Renamed to '{account.label}'.")


@router.post("/setup/linkedin/accounts/{account_id}/disable", response_model=None, dependencies=[Depends(require_admin)])
def disable_linkedin_account(request: Request, account_id: PathId, db: Session = Depends(get_db)) -> Response:
    account = accounts_service.disable_account(db, account_id)
    return _accounts_response(request, db, f"'{account.label}' is disabled - no runs or checks use it.")


@router.post("/setup/linkedin/accounts/{account_id}/enable", response_model=None, dependencies=[Depends(require_admin)])
def enable_linkedin_account(request: Request, account_id: PathId, db: Session = Depends(get_db)) -> Response:
    account = accounts_service.enable_account(db, account_id)
    return _accounts_response(request, db, f"'{account.label}' is enabled.")


@router.post("/setup/linkedin/accounts/{account_id}/connect", response_model=None, dependencies=[Depends(require_admin)])
def connect_linkedin_account(request: Request, account_id: PathId, db: Session = Depends(get_db)) -> Response:
    session_service.start_connect(db, account_id)
    return _accounts_response(request, db, "A Chrome window is opening - log in to LinkedIn there.")


@router.post("/setup/linkedin/accounts/{account_id}/check", response_model=None, dependencies=[Depends(require_admin)])
def check_linkedin_account(request: Request, account_id: PathId, db: Session = Depends(get_db)) -> Response:
    session_service.start_check(db, account_id)
    return _accounts_response(request, db, "Checking the session in the background...")


@router.post("/setup/linkedin/cookie", response_model=None, dependencies=[Depends(require_admin)])
def paste_linkedin_cookie(
    request: Request,
    cookie: str = Form(""),
    label: str = Form(""),
    account_id: str = Form(""),
    db: Session = Depends(get_db),
    admin: TeamMember | None = Depends(require_admin),
) -> Response:
    """Store a pasted li_at (encrypted) on a db-backend account, then validate it with one feed load."""
    target = int(account_id) if account_id.strip().isdigit() else None
    if target is not None:  # a scraper0 account's login lives on its runner: refuse before anything is stored
        session_service.refuse_scraper0_account(db, accounts_service.get_account(db, target))
    account = accounts_service.paste_cookie(db, cookie, label=label or None, account_id=target, owner_member_id=admin.id if admin else None)
    db.commit()  # the check job reads the row from its own session
    try:
        session_service.start_check(db, account.id)
    except DomainError as exc:  # fixscrape D #4: no validation page load during the safety cool-down
        if exc.code != "safety_cooldown":
            raise
        return _accounts_response(request, db, f"Cookie stored encrypted for '{account.label}'. Not validated yet: {exc.message}")
    return _accounts_response(request, db, f"Cookie stored encrypted for '{account.label}' - validating it with one feed load...")


@router.get("/api/session")
def api_session(db: Session = Depends(get_db)) -> JSONResponse:
    return ok(session_service.session_status(db).model_dump(mode="json"))


__all__ = ["router"]
