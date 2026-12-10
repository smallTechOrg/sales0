"""GET /health — the agent-standard probe (public: ``{"status": "ok", "version": "<short sha>"}``, 503 when the
database is down); GET /api/health — the older liveness check, kept as an alias (DB revision and configuration
presence for a signed-in caller, never secret values); GET /status — the Health page (every moving part and what to do
when one is not working; behind the login)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, JSONResponse
from sqlalchemy import text
from sqlalchemy.orm import Session

from sales0.config import get_settings
from sales0.db.engine import get_db, get_engine
from sales0.db.migrate_check import current_revision
from sales0.logging import get_logger
from sales0.web.acting import get_acting_member_optional
from sales0.web.envelope import err, ok

router = APIRouter()
log = get_logger("sales0.web.health")


@router.get("/health")
def probe() -> JSONResponse:
    """Public and cheap (one ``SELECT 1``): Zer0's registry page, uptime checks and the deploy read it."""
    version = get_settings().version
    try:
        with get_engine().connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as exc:  # noqa: BLE001 — health must answer, not crash
        log.error("health_db_error", error_type=type(exc).__name__, exc_info=exc)
        return JSONResponse({"status": "error", "version": version}, status_code=503, headers={"Cache-Control": "no-store"})
    return JSONResponse({"status": "ok", "version": version}, headers={"Cache-Control": "no-store"})


@router.get("/api/health")
def health(request: Request) -> JSONResponse:
    settings = get_settings()
    try:
        revision = current_revision(get_engine())
    except Exception as exc:  # noqa: BLE001 — health must answer, not crash
        log.error("health_db_error", error_type=type(exc).__name__, exc_info=exc)
        return err("db_unavailable", "The database is unavailable — check SALES0_DATABASE_URL and the server log.", 503)
    # Unauthenticated callers (logins enabled, no valid session) learn only that the server is up.
    if getattr(request.state, "auth_enabled", True) and getattr(request.state, "login_member_id", None) is None:
        return ok({"status": "ok"})
    return ok(
        {
            "status": "ok",
            "db_revision": revision,
            "linkedin_mode": settings.linkedin_mode,
            "model": settings.llm_model,
            "api_key_present": settings.api_key_present,
        }
    )


@router.get("/status", response_class=HTMLResponse)
def health_page(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    from sales0.services import health_report
    from sales0.web.acting import clear_flash, pop_flash
    from sales0.web.context import render_page

    flash = pop_flash(request)
    response = render_page(request, db, "health/page.html", {"checks": health_report.report(db), "flash": flash})
    if flash:
        clear_flash(response)
    return response


@router.post("/status/ai-check")
def health_ai_check(request: Request, db: Session = Depends(get_db), member=Depends(get_acting_member_optional)):  # noqa: ANN001, ANN201
    """One tiny AI call to see whether the AI (router0) answers; the result shows on the Health page."""
    from fastapi.responses import RedirectResponse

    from sales0.services import ai_status
    from sales0.web.acting import set_flash

    st = ai_status.check_now(db)
    response = RedirectResponse("/status", status_code=303)
    set_flash(response, "The AI answered: working." if not st.down else f"{st.label}: {st.reason}. {st.fix}", "ok" if not st.down else "error")
    return response
