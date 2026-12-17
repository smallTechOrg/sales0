"""Team page, "acting as" selector and the Google OAuth connect/callback for per-member Gmail.

The callback is a cross-site GET from Google, so CsrfOriginMiddleware (unsafe methods only)
does not touch it; its CSRF defence is the single-use ``state`` bound to the acting member.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from sales0.db.engine import get_db
from sales0.db.models import TeamMember
from sales0.errors import DomainError
from sales0.logging import get_logger
from sales0.services.team import connections as connections_service
from sales0.services.team import members as members_service
from sales0.web.acting import (
    clear_flash,
    get_acting_member_optional,
    get_login_member_optional,
    require_admin,
    pop_flash,
    set_acting_cookie,
    set_flash,
)
from sales0.web.context import PathId
from sales0.web.context import render_page

log = get_logger("sales0.team.web")
router = APIRouter()


def _back(message: str, kind: str = "ok") -> RedirectResponse:
    response = RedirectResponse("/team", status_code=303)
    set_flash(response, message, kind)
    return response


def _safe_next(value: str | None) -> str:
    if value and value.startswith("/") and not value.startswith("//") and "\\" not in value:
        return value
    return "/team"


@router.get("/team", response_class=HTMLResponse)
def team_page(
    request: Request,
    db: Session = Depends(get_db),
    acting: TeamMember | None = Depends(get_acting_member_optional),
) -> Response:
    rows: list[dict[str, Any]] = [
        {"member": m, "connection": connections_service.connection_status(db, m.id)}
        for m in members_service.list_members(db)
    ]
    flash = pop_flash(request)
    response = render_page(request, db, "team/page.html", {"rows": rows, "flash": flash})
    if flash:
        clear_flash(response)
    return response


@router.post("/team/acting")
def switch_acting(
    request: Request,
    member_id: int = Form(...),
    next: str = Form("/team"),
    db: Session = Depends(get_db),
    login: TeamMember | None = Depends(get_login_member_optional),
) -> Response:
    # With accounts on, only an ADMIN may act as someone else; everyone else is always themselves.
    if getattr(request.state, "auth_enabled", False) and (login is None or login.role != "admin"):
        raise DomainError("forbidden", "Only an admin can act as another team member.", 403)
    member = db.get(TeamMember, member_id)
    if member is None or not member.active:
        raise DomainError("not_found", "That team member is not available - refresh the page.", 404)
    response = RedirectResponse(_safe_next(next), status_code=303)
    set_acting_cookie(response, member.id)
    return response


@router.post("/team/members")
def add_member(
    name: str = Form(...),
    email: str = Form(...),
    role: str = Form("member"),
    db: Session = Depends(get_db),
    admin: TeamMember = Depends(require_admin),
) -> Response:
    member = members_service.add_member(db, name, email, role)
    return _back(f"Added {member.name}. They sign in with Google via Zer0 as {member.email}; their Gmail comes through Zer0.")


@router.post("/team/members/{member_id}/active")
def set_member_active(
    member_id: PathId,
    active: str = Form(...),
    db: Session = Depends(get_db),
    admin: TeamMember = Depends(require_admin),
) -> Response:
    member = members_service.set_active(db, member_id, active == "1", by=admin)
    return _back(f"{member.name} is now {'active' if member.active else 'inactive'}.")
