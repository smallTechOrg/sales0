"""scraper0 backend (SMA-187 Phase 4): the Setup row's two admin actions, the Runs page step poller and the bearer tick.

- ``POST /setup/linkedin/accounts/{id}/reads`` (admin): read backend browser | scraper0 + the scraper0 email.
- ``POST /setup/linkedin/accounts/{id}/scraper0-check`` (admin): one ``GET /v1/runners`` -> one status line; 409 for a
  disabled account or one that does not read through scraper0 (``scraper0_status.check``).
- ``POST /scraper0/advance`` (editors and admins; a viewer session is refused read-only by ``web/auth.py`` and the Runs
  panel omits the poller for it; hosted only): one bounded batch of driver steps, 204.
- ``POST /api/scraper0/tick`` (``Authorization: Bearer $SALES0_SCRAPER0_TICK_TOKEN``; hosted only): the same, JSON,
  for an external scheduler, then the reply check when it is due. 404 when the token is unset or in local mode.

The scraper0 API key is never rendered, returned or logged here.
"""

from __future__ import annotations

import hashlib
import hmac

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from sqlalchemy.orm import Session

from sales0.config import get_settings
from sales0.db.engine import get_db
from sales0.errors import DomainError
from sales0.logging import get_logger
from sales0.services import linkedin_accounts as accounts_service
from sales0.services import scraper0_status
from sales0.web.acting import require_admin
from sales0.web.context import PathId, render_html
from sales0.web.envelope import ok
from sales0.web.routes import setup as setup_routes

router = APIRouter()
log = get_logger("sales0.web.scraper0")

ADVANCED_EVENT = "scraper0-advanced"


def _not_found() -> DomainError:
    return DomainError("not_found", "That item no longer exists - refresh the page.", 404)


# ---------------------------------------------------------------------- Setup row
@router.post("/setup/linkedin/accounts/{account_id}/reads", response_model=None, dependencies=[Depends(require_admin)])
def set_reads(
    request: Request,
    account_id: PathId,
    read_backend: str = Form(""),
    scraper0_run_as: str = Form(""),
    db: Session = Depends(get_db),
) -> Response:
    run_as = scraper0_run_as.strip() or None
    view = accounts_service.set_read_backend(db, account_id, read_backend.strip(), run_as, settings=get_settings())
    if view.read_backend == "scraper0":
        notice = f"'{view.label}' now reads LinkedIn through the scraper0 runner of {view.scraper0_email}."
    else:
        notice = f"'{view.label}' reads LinkedIn with this app's browser again."
    return setup_routes._accounts_response(request, db, notice)


@router.post("/setup/linkedin/accounts/{account_id}/scraper0-check", response_class=HTMLResponse, dependencies=[Depends(require_admin)])
def check_scraper0(request: Request, account_id: PathId, db: Session = Depends(get_db)) -> HTMLResponse:
    status = scraper0_status.check(db, account_id)
    html = render_html(request, "setup/_scraper0_status.html", {"account_id": account_id, "status": status})
    return HTMLResponse(html)


# ---------------------------------------------------------------------- hosted step driver
def _advance(db: Session):  # noqa: ANN202 - scraper0_driver.AdvanceReport
    from sales0.services import scraper0_driver

    return scraper0_driver.advance_due(db, budget_s=get_settings().scraper0_step_budget_s)


@router.post("/scraper0/advance", response_model=None)
def advance(db: Session = Depends(get_db)) -> Response:
    """The Runs page poller (behind the login like every page). Local mode has nothing to drive: 404."""
    if not get_settings().is_hosted:
        raise _not_found()
    _advance(db)
    return Response(status_code=204, headers={"HX-Trigger": ADVANCED_EVENT, "Cache-Control": "no-store"})


def _digest(value: str) -> bytes:
    return hashlib.sha256(value.encode("utf-8")).digest()


def require_tick_token(request: Request) -> None:
    settings = get_settings()
    expected = settings.scraper0_tick_token_value
    if not settings.is_hosted or not expected:
        raise _not_found()
    scheme, _, supplied = request.headers.get("authorization", "").partition(" ")
    if not (scheme.lower() == "bearer" and hmac.compare_digest(_digest(supplied.strip()), _digest(expected))):
        log.warning("scraper0_tick_rejected", client=request.client.host if request.client else "unknown")
        raise DomainError("unauthorized", "Invalid or missing scraper0 tick token.", 401)


REPLY_CHECK_BUDGET_S = 15.0  # the scheduler waits 60 s for the whole tick; one AI call may still be running at the end
TICK_WORK_S = 35.0


def _check_replies(used_s: float) -> bool:
    """The tick is the hosted app's only timer, so it also asks for the reply check (every
    ``SALES0_WORKER_REPLY_CHECK_MINUTES``; the service throttles). Never fails the tick: LinkedIn runs depend on it."""
    from sales0.services import replies

    if not replies.via_timer() or used_s > TICK_WORK_S - REPLY_CHECK_BUDGET_S:
        return False  # this minute went to LinkedIn: the next tick asks again
    try:
        return bool(replies.check_from_worker(budget_s=REPLY_CHECK_BUDGET_S)["ran"])
    except Exception as exc:  # noqa: BLE001
        log.exception("tick_reply_check_failed", error_type=type(exc).__name__)
        return False


@router.post("/api/scraper0/tick", dependencies=[Depends(require_tick_token)])
def tick(db: Session = Depends(get_db)) -> JSONResponse:
    report = _advance(db)
    runs = sorted({s.run_id for s in report.steps if s.run_id is not None})
    tasks = sorted({s.task_id for s in report.steps if s.task_id is not None})
    replies_checked = _check_replies(report.elapsed_ms / 1000)
    response = ok(
        {
            "replies_checked": replies_checked,
            "steps": len(report.steps),
            "claimed": sum(1 for s in report.steps if s.did == "claimed"),
            "runs": runs,
            "tasks": tasks,
            "elapsed_ms": report.elapsed_ms,
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


__all__ = ["ADVANCED_EVENT", "router"]
