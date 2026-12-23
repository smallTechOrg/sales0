"""Runs page (slice G): Run now + live progress (htmx polling), history, run detail."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.orm import Session

from sales0.config import get_settings
from sales0.db.engine import get_db
from sales0.db.models import TeamMember
from sales0.errors import DomainError
from sales0.services import runs as runs_service
from sales0.services.views import RunView
from sales0.web.acting import get_acting_member_optional, require_admin
from sales0.web.context import PathId
from sales0.web.context import cooldown_clock, cost_badge_oob, hosted_worker, is_htmx, redirect, render_html, render_page
from sales0.web.envelope import ok

router = APIRouter()

ACTIVE_STATUSES = frozenset({"queued", "running"})

ABORT_LABELS = {
    "checkpoint": "LinkedIn checkpoint detected",
    "captcha": "LinkedIn captcha detected",
    "logout": "LinkedIn logged out (the session expired)",
    "rate_limited": "LinkedIn rate limit detected",
}


INTERRUPTED_TEXT = (
    "Interrupted by server restart — the next run continues with the keywords it had not reached"
)
NOT_LOGGED_IN_PREFIX = "Not logged in to LinkedIn"

DRIFT_ALERT_TEXT = (
    "LinkedIn's page layout may have changed — {n} keyword(s) returned results sales0 couldn't fully read. "
    "Some posts may be missing. See the per-keyword log."
)


def outcome_view(run: RunView, *, last: bool = False, cooldown_until: datetime | None = None) -> dict[str, str] | None:
    """The one-line outcome for a finished run (None while it is still active).

    ``last=True`` phrases it as the previous run's outcome ("Last run finished — …") for a
    fresh /runs load after the run ended. ``cooldown_until`` (Phase 1.1) adds the
    "Next run allowed after HH:MM" line to a safety stop while the cool-down applies."""
    if run.status in ACTIVE_STATUSES:
        return None
    subject = "Last run" if last else "Run"
    if run.status == "succeeded":
        relevant = run.posts_relevant
        noun = "enquiry" if relevant == 1 else "enquiries"
        text = f"{subject} finished — {relevant} new {noun}"
        if run.abort_reason == "daily_post_cap":
            text += ". Daily post limit reached — the remaining keywords were skipped"
        return {"kind": "ok", "text": text}
    if run.status == "aborted" and not run.abort_reason:
        # Phase 1.4: a server restart cut the run short. Amber, not red; the next run continues.
        return {"kind": "warn", "text": run.error_message or INTERRUPTED_TEXT}
    if run.status == "aborted":
        label = ABORT_LABELS.get(run.abort_reason or "", f"LinkedIn safety stop ({run.abort_reason or 'unknown'})")
        view = {
            "kind": "error",
            "text": f"{subject} stopped: {label}",
            "guidance": "Posts saved before the stop were kept and triaged. Press Connect LinkedIn in Setup — "
            "the sales0 Chrome window opens on LinkedIn so you can resolve it.",
        }
        if cooldown_until is not None:
            view["cooldown"] = f"Next run allowed after {cooldown_clock(cooldown_until)}"
        return view
    message = run.error_message or "The run failed — details are in the server log."
    view = {"kind": "error", "text": f"Last run failed: {message}" if last else message}
    if message.startswith(NOT_LOGGED_IN_PREFIX):
        view["setup_link"] = "1"
    return view


def drift_alert(run: RunView | None) -> str | None:
    """The run-level layout-drift alert text (ui.md) for a finished run with warnings."""
    if run is None or run.status in ACTIVE_STATUSES or not getattr(run, "layout_warnings", 0):
        return None
    return DRIFT_ALERT_TEXT.format(n=run.layout_warnings)


def _caps() -> dict[str, int]:
    s = get_settings()
    return {"max_keywords": s.scrape_max_keywords_per_run, "max_posts": s.scrape_max_posts_per_keyword}


def _scraper0_run(db: Session, run: RunView | None, active: bool) -> dict | None:
    """Hosted, an active run the scraper0 step driver owns (or will claim: its account reads through scraper0): the
    Runs panel's note + step poller. ``email`` is the account's scraper0 email (shown, never logged)."""
    settings = get_settings()
    if not (active and run is not None and settings.is_hosted):
        return None
    from sales0.db.models import ScrapeRun
    from sales0.services import linkedin_accounts, read_backend
    from sales0.services.scraper0_driver import WORKER_NAME

    row = db.get(ScrapeRun, run.id)
    if row is None:
        return None
    account_id = row.linkedin_account_id
    if row.worker_name != WORKER_NAME and read_backend.backend_of(db, account_id) != "scraper0":
        return None
    return {"email": linkedin_accounts.scraper0_run_as(db, account_id), "poll_s": f"{settings.scraper0_poll_s:g}"}


def _idle_scraper0(db: Session, active: bool) -> dict | None:
    """Hosted and idle, when the default account (the one "Queue a run" uses) reads through scraper0: the panel says
    the person's scraper0 runner does the run, not the laptop worker. ``email`` is shown, never logged."""
    if active or not get_settings().is_hosted:
        return None
    from sales0.services import linkedin_accounts, read_backend

    try:
        if read_backend.backend_of(db, None) != "scraper0":
            return None
        return {"email": linkedin_accounts.scraper0_run_as(db, None)}
    except DomainError:
        return None


def _panel_ctx(db: Session, run: RunView | None, last_run: RunView | None = None) -> dict:
    """``run`` is the run this panel tracks (data-run-id, polling); ``last_run`` is only
    shown as a "Last run …" outcome on a fresh idle page and never sets data-run-id, so a
    client waiting for the panel to pick up a NEW run is not fooled by the old one."""
    active = run is not None and run.status in ACTIVE_STATUSES
    cooldown = None if active else runs_service.safety_cooldown_until(db)
    if run is not None:
        outcome = outcome_view(run, cooldown_until=cooldown)
    elif last_run is not None:
        outcome = outcome_view(last_run, last=True, cooldown_until=cooldown)
    else:
        outcome = None
    eligibility = None if active else runs_service.run_eligibility(db)
    if outcome and eligibility is not None and eligibility.reason_code == "safety_cooldown":
        # The disabled Run-now reason already states the time; say it once (ui-ux.md).
        outcome = {k: v for k, v in outcome.items() if k != "cooldown"}
    return {
        "drift_alert": drift_alert(run if run is not None else last_run),
        "run": run,
        "last_run": last_run if run is None else None,
        "active": active,
        "outcome": outcome,
        "eligibility": eligibility,
        "caps": _caps(),
        "hosted": get_settings().is_hosted,
        "worker": hosted_worker(db),
        "scraper0_run": _scraper0_run(db, run, active),
        "idle_scraper0": _idle_scraper0(db, active),
    }


def _history_html(request: Request, db: Session, *, oob: bool = False) -> str:
    return render_html(request, "runs/_history.html", {"runs": runs_service.list_runs(db), "oob": oob})


def _reap_if_hosted(db: Session) -> None:
    """Hosted: a claimed run whose worker went silent is ended when someone looks (no timer thread exists)."""
    if get_settings().is_hosted:
        from sales0.services import worker_service

        worker_service.reap_stale(db)


@router.get("/runs", response_class=HTMLResponse)
def runs_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    _reap_if_hosted(db)
    history = runs_service.list_runs(db)
    active = runs_service.active_run(db)
    ctx = _panel_ctx(db, active, last_run=history[0] if active is None and history else None)
    ctx["runs"] = history
    return render_page(request, db, "runs/page.html", ctx)


@router.post("/runs", response_model=None, dependencies=[Depends(require_admin)])
def run_now(
    request: Request, db: Session = Depends(get_db), member: TeamMember | None = Depends(get_acting_member_optional)
) -> Response:
    run = runs_service.start_run(db, actor_user_id=member.id if member else None)
    if not is_htmx(request):
        return redirect("/runs")
    panel = render_html(request, "runs/_panel.html", _panel_ctx(db, run))
    return HTMLResponse(panel + _history_html(request, db, oob=True), headers={"HX-Trigger": "session-changed"})


@router.post("/runs/{run_id}/cancel", response_model=None, dependencies=[Depends(require_admin)])
def cancel_run(
    request: Request, run_id: PathId, db: Session = Depends(get_db), member: TeamMember | None = Depends(get_acting_member_optional)
) -> Response:
    """Hosted: drop a queued run, or ask the worker to stop a claimed one at its next heartbeat."""
    from sales0.services import worker_service

    message = worker_service.cancel_run(db, run_id, actor_user_id=member.id if member else None)
    if not is_htmx(request):
        return redirect("/runs")
    run = runs_service.get_run(db, run_id).run
    panel = render_html(request, "runs/_panel.html", _panel_ctx(db, run if run.status in ACTIVE_STATUSES else None, last_run=run))
    return HTMLResponse(panel + _history_html(request, db, oob=True), headers={"HX-Trigger": "session-changed", "X-Message": message})


@router.get("/runs/{run_id}/progress", response_class=HTMLResponse)
def run_progress(request: Request, run_id: PathId, db: Session = Depends(get_db)) -> HTMLResponse:
    _reap_if_hosted(db)
    run = runs_service.get_run(db, run_id).run
    ctx = _panel_ctx(db, run)
    # The history table refreshes out-of-band on every poll so the active row's counters
    # (Keywords 1/3, Seen, New, …) move with the panel instead of staying "Queued 0/0".
    body = render_html(request, "runs/_panel.html", ctx) + cost_badge_oob(db) + _history_html(request, db, oob=True)
    if ctx["active"]:
        return HTMLResponse(body)
    # Final render: polling stops (no hx-trigger); the header status light refreshes once.
    return HTMLResponse(body, headers={"HX-Trigger": "session-changed"})


@router.get("/runs/{run_id}", response_class=HTMLResponse)
def run_detail(request: Request, run_id: PathId, db: Session = Depends(get_db)) -> HTMLResponse:
    detail = runs_service.get_run(db, run_id)
    active = detail.run.status in ACTIVE_STATUSES
    # The cool-down line belongs to the latest run only (the stop that started it).
    latest = runs_service.list_runs(db, limit=1)
    is_latest = bool(latest) and latest[0].id == detail.run.id
    cooldown = runs_service.safety_cooldown_until(db) if is_latest and not active else None
    return render_page(
        request,
        db,
        "runs/detail.html",
        {
            "detail": detail,
            "run": detail.run,
            "outcome": outcome_view(detail.run, cooldown_until=cooldown),
            "drift_alert": drift_alert(detail.run),
            "active": active,
        },
    )


@router.get("/runs/{run_id}/layout-samples.html", response_model=None)
def layout_samples(run_id: PathId, db: Session = Depends(get_db)) -> Response:
    """The run's layout samples as a DOWNLOAD only: untrusted markup, so it is never rendered by the app (attachment,
    text/plain, sandboxed)."""
    body = runs_service.layout_samples_file(db, run_id)
    return Response(
        content=body, media_type="text/plain; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="sales0-run-{run_id}-layout-samples.html"',
            "Content-Security-Policy": "sandbox", "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/api/runs/{run_id}")
def api_run(run_id: PathId, db: Session = Depends(get_db)) -> JSONResponse:
    return ok(runs_service.get_run(db, run_id).model_dump(mode="json"))


__all__ = ["drift_alert", "outcome_view", "router"]
