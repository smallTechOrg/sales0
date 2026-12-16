""""Sign in with Google" via Zer0 (contract B, docs/zer0-identity.md): OIDC authorization code + PKCE (S256).

``GET /auth/zer0/start`` creates state, nonce and a PKCE verifier, keeps them in a short-lived ENCRYPTED cookie bound
to this browser, and redirects to Zer0's authorization endpoint. ``GET /auth/zer0/callback`` checks the state against
that cookie, exchanges the code (client_secret_basic + code_verifier), verifies the ID token (RS256 via JWKS, iss, aud =
client id, exp/iat with 60 s skew, nonce, tenant), maps the person to a team member (``services/team/zer0_login``) and
starts sales0's OWN session (its cookie, lifetime and logout). Only active when SALES0_ZER0_ISSUER, _CLIENT_ID,
_CLIENT_SECRET and _TENANT are all set; otherwise both paths answer 404.

The redirect URI is built from the Host the browser is on (already checked against SALES0_ALLOWED_HOSTS /
SALES0_PUBLIC_URL by the auth middleware): https for any public name, the request's own scheme on loopback.
So https://sales0.smalltech.in/auth/zer0/callback when the app is opened there; register it in Zer0 exactly.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from cryptography.fernet import Fernet, InvalidToken
from fastapi import APIRouter, Depends, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy.orm import Session

from sales0.config import LOOPBACK_HOSTS, Settings
from sales0.db.engine import get_db
from sales0.errors import DomainError
from sales0.integrations import zer0
from sales0.logging import get_logger
from sales0.services.team import accounts, crypto
from sales0.services.team import zer0_login
from sales0.web import auth, cookies

log = get_logger("sales0.auth.zer0")
router = APIRouter()

START_PATH = "/auth/zer0/start"
CALLBACK_PATH = "/auth/zer0/callback"
PENDING_COOKIE = "sales0_zer0_auth"
PENDING_TTL_S = 600
NO_STORE = {"Cache-Control": "no-store"}
START_AGAIN = "That sign-in took too long or was started in another tab. Press Sign in with Google again."


def _settings(request: Request) -> Settings:
    return request.app.state.auth_settings


def _enabled(settings: Settings) -> None:
    if not settings.zer0_login_enabled:
        raise DomainError("not_found", "Not found.", 404)


def code_challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).decode("ascii").rstrip("=")


def redirect_uri(request: Request) -> str:
    """The callback on the host the browser is using (the middleware has already allowed that host)."""
    host_header = request.headers.get("host", "").strip()
    hostname = auth.request_hostname(request)
    scheme = request.url.scheme if hostname in LOOPBACK_HOSTS or hostname == "testserver" else "https"
    return f"{scheme}://{host_header}{CALLBACK_PATH}"


def _fernet(settings: Settings) -> Fernet:
    # Its own key (derived from SALES0_SECRET_KEY for this purpose only), not the Gmail-token key.
    return Fernet(base64.urlsafe_b64encode(crypto._derive(crypto.master_secret(settings), b"zer0-pending-sign-in")))


def _pending_value(data: dict[str, str | int], settings: Settings) -> str:
    return _fernet(settings).encrypt(json.dumps(data, separators=(",", ":")).encode("utf-8")).decode("ascii")


def _read_pending(request: Request, settings: Settings) -> dict | None:
    raw = request.cookies.get(PENDING_COOKIE)
    if not raw:
        return None
    try:
        data = json.loads(_fernet(settings).decrypt(raw.encode("ascii"), ttl=PENDING_TTL_S))
    except (InvalidToken, ValueError, TypeError, UnicodeError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("e"), int) or data["e"] <= time.time():
        return None
    if not all(isinstance(data.get(k), str) and data.get(k) for k in ("s", "n", "v", "r")):
        return None
    return data


def _fail(request: Request, message: str, status: int, next_path: str = auth.DEFAULT_NEXT) -> Response:
    from sales0.web.routes.auth import _login_page

    response = _login_page(request, next_path, error=message, status=status)
    cookies.delete_cookie(response, PENDING_COOKIE)
    return response


@router.get(START_PATH, include_in_schema=False)
def zer0_start(request: Request, next: str | None = None) -> Response:
    settings = _settings(request)
    _enabled(settings)
    target = auth.safe_next(next)
    state, nonce, verifier = crypto.random_token(32), crypto.random_token(32), crypto.random_token(48)
    callback = redirect_uri(request)
    params = {
        "response_type": "code",
        "client_id": settings.zer0_client_id or "",
        "redirect_uri": callback,
        "scope": "openid email profile",
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge(verifier),
        "code_challenge_method": "S256",
        "tenant": settings.zer0_tenant or "",
        # SMA-229: ask Zer0 for Google's account chooser on every sign-in (ignored until Zer0 honours it).
        "prompt": "select_account",
    }
    try:
        location = zer0.get_client(settings).authorize_url(params)
    except zer0.Zer0Error as exc:
        return _fail(request, exc.message, 503, target)
    response = RedirectResponse(location, status_code=303, headers=NO_STORE)
    pending = {"s": state, "n": nonce, "v": verifier, "r": callback, "x": target, "e": int(time.time()) + PENDING_TTL_S}
    cookies.set_cookie(response, PENDING_COOKIE, _pending_value(pending, settings), settings=settings, max_age=PENDING_TTL_S)
    log.info("zer0_login_started")
    return response


@router.get(CALLBACK_PATH, include_in_schema=False)
def zer0_callback(
    request: Request,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
    db: Session = Depends(get_db),
) -> Response:
    settings = _settings(request)
    _enabled(settings)
    pending = _read_pending(request, settings)
    if pending is None:
        log.warning("zer0_login_failed", reason="no_pending")
        return _fail(request, START_AGAIN, 400)
    target = auth.safe_next(pending.get("x"))
    if not state or not hmac.compare_digest(state.encode(), pending["s"].encode()):
        log.warning("zer0_login_failed", reason="state")
        return _fail(request, START_AGAIN, 400, target)
    if error:
        log.warning("zer0_login_failed", reason="provider_error", error=error[:60])
        message = ("Zer0 did not sign you in: you may not have access to sales0. Ask a Zer0 admin."
                   if error == "access_denied" else "Zer0 did not sign you in. Try again.")
        return _fail(request, message, 403, target)
    if not code:
        log.warning("zer0_login_failed", reason="no_code")
        return _fail(request, "Zer0 sent no sign-in code. Try again.", 400, target)
    client = zer0.get_client(settings)
    try:
        id_token = client.exchange_code(
            code=code, redirect_uri=pending["r"], code_verifier=pending["v"],
            client_id=settings.zer0_client_id or "",
            client_secret=settings.zer0_client_secret.get_secret_value() if settings.zer0_client_secret else "",
        )
        identity = client.verify(
            id_token, audience=settings.zer0_client_id or "", tenant=settings.zer0_tenant or "",
            nonce=pending["n"], max_lifetime_s=zer0.ID_TOKEN_MAX_LIFETIME_S,
        )
    except zer0.Zer0Error as exc:
        log.warning("zer0_login_failed", reason=exc.reason)
        if exc.reason == "tenant":
            return _fail(request, "You signed in to a different organisation in Zer0. Sign in again and pick the right one.", 403, target)
        status = 502 if exc.reason in ("exchange", "unavailable") else 400
        return _fail(request, f"Sign-in failed: {exc.message}", status, target)
    try:
        member = zer0_login.member_for_identity(db, identity, now=auth.now())
    except DomainError as exc:
        db.rollback()
        log.warning("zer0_login_refused", reason=exc.code, sub=identity.sub, tenant=identity.tenant)
        return _fail(request, exc.message, exc.http_status, target)
    ip = auth.client_ip(request, settings)
    accounts.revoke_session(db, auth.cookie_sid(request, settings))  # a fresh session id at every sign-in
    sid, expires = accounts.create_session(db, member, settings, remember=False, ip=ip, now=auth.now(), zer0_role=identity.role)
    db.commit()
    log.info("login_ok", method="zer0", client=ip, member_id=member.id, sub=identity.sub, tenant=identity.tenant, role=identity.role)
    response = RedirectResponse(target, status_code=303, headers=NO_STORE)
    cookies.delete_cookie(response, PENDING_COOKIE)
    auth.set_session_cookie(response, settings, sid, expires)
    return response
