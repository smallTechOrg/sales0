"""Per-member Gmail access, borrowed from Zer0 (SMA-235).

Zer0 holds the organisation's Google Workspace access and decides per call whether sales0 may use a member's mailbox
(the member's role on sales0, the agent link ``sales0 → google``). sales0 stores no Google tokens and nobody connects
Gmail here.

Public API for the outreach services:

* ``client_for_member(member_id, *, http=None) -> GmailClient``
* ``verify_client_identity(member_id, client) -> str``  (the address mail will really go from)
* ``record_failure(member_id, exc)``  (kept for callers; Zer0 decides access, so nothing is stored)
* ``connection_status(db, member_id) -> ConnectionView``

Tests inject a fake with ``set_client_factory(lambda member_id, http: FakeGmailClient(...))``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

import httpx
from sqlalchemy.orm import Session

from sales0.config import get_settings
from sales0.db.engine import session_scope
from sales0.integrations.gmail.client import GmailClient, RealGmailClient
from sales0.integrations.gmail.errors import GmailAuthError, GmailError
from sales0.logging import get_logger
from sales0.services.team.members import get_member, normalise_email

log = get_logger("sales0.team.connections")

NOT_CONNECTED = "not_connected"
VIA_ZER0_LABEL = "Through Zer0"
NOT_SET_UP_LABEL = "Not set up"
NOT_SET_UP_ERROR = "Gmail comes through Zer0: set SALES0_ZER0_ISSUER, SALES0_ZER0_CLIENT_ID and SALES0_ZER0_CLIENT_SECRET."

ClientFactory = Callable[[int, "httpx.Client | None"], GmailClient]
_factory: ClientFactory | None = None


def set_client_factory(factory: ClientFactory | None) -> None:
    """Install (or clear with None) the factory ``client_for_member`` uses. Test seam."""
    global _factory
    _factory = factory


def reset_client_factory() -> None:
    set_client_factory(None)


@dataclass(frozen=True)
class ConnectionView:
    member_id: int
    status: str  # connected | not_connected
    label: str
    email: str | None
    connected_at: datetime | None
    last_error: str | None
    via_zer0: bool = True

    @property
    def usable(self) -> bool:
        return self.status == "connected"


def _zer0_ready() -> bool:
    s = get_settings()
    secret = s.zer0_client_secret.get_secret_value() if s.zer0_client_secret else ""
    return bool(s.zer0_issuer and s.zer0_client_id and secret)


def connection_status(db: Session, member_id: int) -> ConnectionView:
    """Every member is "connected" when sales0 can ask Zer0 (or a test factory is installed); Zer0 decides per call,
    so a refusal (no role on sales0, link off) surfaces when the mail is read or sent."""
    member = get_member(db, member_id)
    email = normalise_email(member.email)
    if _factory is not None or _zer0_ready():
        return ConnectionView(member_id, "connected", VIA_ZER0_LABEL, email, None, None)
    return ConnectionView(member_id, NOT_CONNECTED, NOT_SET_UP_LABEL, email, None, NOT_SET_UP_ERROR)


def record_failure(member_id: int, exc: Exception) -> None:
    """Logs a Gmail access failure. Nothing is stored: Zer0 decides access on every call."""
    if isinstance(exc, GmailAuthError):
        log.warning("gmail_access_refused", member_id=member_id, error=str(exc)[:300])


def client_for_member(member_id: int, *, http: httpx.Client | None = None) -> GmailClient:
    """A Gmail client acting as this member, with access borrowed from Zer0. Raises GmailNotConfigured when sales0
    is not set up to ask Zer0. Tests inject a fake through ``set_client_factory``."""
    if _factory is not None:
        return _factory(member_id, http)
    from sales0.integrations.gmail.zer0 import provider_for

    with session_scope() as db:
        email = normalise_email(get_member(db, member_id).email)
    client = http or httpx.Client(timeout=30)
    return RealGmailClient(provider_for(email, get_settings(), client), client)  # type: ignore[arg-type]


def verify_client_identity(member_id: int, client: GmailClient) -> str:
    """Ask Gmail who the client really is and require it to equal the member's email.
    Returns the address; raises GmailAuthError on a mismatch."""
    try:
        address = normalise_email(client.profile_email())
    except GmailError as exc:
        record_failure(member_id, exc)
        raise
    with session_scope() as db:
        expected = normalise_email(get_member(db, member_id).email)
    if address != expected:
        err = GmailAuthError(f"Gmail answered as {address} but this member's address is {expected}.")
        record_failure(member_id, err)
        raise err
    return address
