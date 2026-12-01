"""Login page, logout and the own-account page (``spec/api.md`` -> Login, Accounts).

"Sign in with Google" via Zer0 (``routes/zer0_auth.py``) is the only way in: ``/login`` shows that button and nothing
else; there is no password form.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from sqlalchemy.orm import Session

from sales0.config import Settings
from sales0.db.engine import get_db
from sales0.db.models import TeamMember
from sales0.logging import get_logger
from sales0.services.team import accounts
from sales0.web import auth
from sales0.web.acting import clear_flash, get_login_member_optional, pop_flash
from sales0.web.templating import get_templates

log = get_logger("sales0.auth")
router = APIRouter()

NO_STORE = {"Cache-Control": "no-store"}


def _settings(request: Request) -> Settings:
    return request.app.state.auth_settings  # set by auth.install


def _login_page(request: Request, next_path: str, *, error: str | None = None, status: int = 200) -> Response:
    flash = pop_flash(request)
    response = get_templates().TemplateResponse(
        request, "auth/login.html", {"next_path": next_path, "error": error, "flash": flash},
        status_code=status, headers=NO_STORE,
    )
    if flash:
        clear_flash(response)
    return response


@router.get("/login", include_in_schema=False)
async def login_page(request: Request, next: str | None = None) -> Response:
    if not accounts.auth_enabled(_settings(request)):
        return RedirectResponse("/app", status_code=303)  # local open mode: nothing to sign in to
    target = auth.safe_next(next)
    if getattr(request.state, "login_member_id", None):
        return RedirectResponse(target, status_code=303)
    return _login_page(request, target)


@router.post("/logout", include_in_schema=False)
async def logout(request: Request, db: Session = Depends(get_db)) -> Response:
    settings = _settings(request)
    accounts.revoke_session(db, auth.cookie_sid(request, settings))
    response = RedirectResponse("/login" if accounts.auth_enabled(settings) else "/", status_code=303, headers=NO_STORE)
    auth.clear_session(response, settings)
    return response


# ---------------------------------------------------------------------- own account
@router.get("/account", response_class=HTMLResponse)
def account_page(request: Request, db: Session = Depends(get_db), me: TeamMember | None = Depends(get_login_member_optional)) -> Response:
    from sales0.web.context import render_page

    flash = pop_flash(request)
    response = render_page(request, db, "account/page.html", {"me": me, "flash": flash})
    if flash:
        clear_flash(response)
    return response
