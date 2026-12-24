"""``POST /api/replies/tick``: check every member's Gmail for replies (SMA-271).

Cloud Run has no timer of its own, so the Cloud Scheduler job ``sales0-replies-tick`` (smallTechOrg/infra) calls this once
an hour. It signs the call as the service account ``SALES0_SCHEDULER_ACCOUNT`` (a Google OIDC token for this URL), so there
is no shared secret to store or rotate. Not behind the login (``web/auth.py`` ``OPEN_PATHS``): 404 when the account is unset
or in local mode, 401 for any other caller. ``replies.check_scheduled`` throttles, so an extra call costs nothing.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from sales0.config import get_settings
from sales0.errors import DomainError
from sales0.logging import get_logger
from sales0.web.envelope import ok

router = APIRouter()
log = get_logger("sales0.web.replies_tick")

PATH = "/api/replies/tick"


def google_claims(token: str, audience: str) -> dict[str, Any]:
    """The verified claims of a Google-signed token (signature, expiry, issuer and audience checked), else an error."""
    from google.auth.transport.requests import Request as GoogleRequest
    from google.oauth2 import id_token

    return dict(id_token.verify_oauth2_token(token, GoogleRequest(), audience))


def require_scheduler(request: Request) -> None:
    from google.auth.exceptions import TransportError

    settings = get_settings()
    if not settings.is_hosted or not settings.scheduler_account:
        raise DomainError("not_found", "That item no longer exists - refresh the page.", 404)
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    refused = DomainError("unauthorized", "Only sales0's Cloud Scheduler job may call this.", 401)
    if scheme.lower() != "bearer" or not token.strip():
        raise refused
    try:
        claims = google_claims(token.strip(), (settings.public_url or "").rstrip("/") + PATH)
    except TransportError as exc:  # Google's keys could not be fetched: not the caller's fault, the scheduler retries
        log.warning("scheduler_keys_unavailable", error_type=type(exc).__name__)
        raise DomainError("unavailable", "Could not check the caller right now.", 503) from exc
    except Exception as exc:  # noqa: BLE001 - malformed, expired, another audience: never a 500, never the token itself
        log.warning("scheduler_rejected", error_type=type(exc).__name__)
        raise refused from exc
    if claims.get("email_verified") is not True or str(claims.get("email", "")).lower() != settings.scheduler_account.lower():
        log.warning("scheduler_rejected", error_type="wrong_account")
        raise refused


@router.post(PATH, dependencies=[Depends(require_scheduler)])
def tick() -> JSONResponse:
    from sales0.services import replies

    response = ok(replies.check_scheduled())
    response.headers["Cache-Control"] = "no-store"
    return response


__all__ = ["PATH", "router"]
