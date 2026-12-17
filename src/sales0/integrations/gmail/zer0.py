"""Gmail access borrowed from Zer0 (SMA-235): no per-member consent, no stored refresh tokens.

Zer0 holds the organisation's Google Workspace access. For each member, sales0 asks Zer0's token endpoint for a
short-lived Google access token for that member's mailbox (RFC 8693 token exchange, mailbox subject, authenticated
with sales0's Zer0 client id and secret). Zer0 lends it only when the member has a role on sales0 in Zer0 (editor,
since sales0 drafts and sends) and the agent link ``sales0 → google`` allows the scopes.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from sales0.integrations.gmail.auth import SCOPE_COMPOSE, SCOPE_MODIFY, SCOPE_READONLY
from sales0.integrations.gmail.errors import GmailAuthError, GmailNotConfigured, GmailTransientError

GRANT_TYPE = "urn:ietf:params:oauth:grant-type:token-exchange"
TYPE_MAILBOX = "urn:zer0:params:oauth:token-type:mailbox"
TYPE_ACCESS_TOKEN = "urn:ietf:params:oauth:token-type:access_token"
# gmail.modify covers reading, drafting, sending and trash: everything sales0 does in Gmail.
ZER0_SCOPES = "google:gmail.modify"


@dataclass(frozen=True)
class _Mailbox:
    email: str


@dataclass
class Zer0TokenProvider:
    """Hands out a Google access token for ``email``, borrowed from Zer0 and reused until a minute before expiry.

    Same interface as ``TokenProvider`` (``access_token`` and ``require_scopes``), so ``RealGmailClient`` uses either.
    """

    email: str
    issuer: str
    client_id: str
    client_secret: str
    http: httpx.Client
    clock: Callable[[], float] = time.time
    _access: str | None = field(default=None, init=False)
    _expires_at: float = field(default=0.0, init=False)

    @property
    def token(self) -> _Mailbox:
        """The mailbox this provider is for (``RealGmailClient`` reads ``token.email``)."""
        return _Mailbox(self.email)

    def require_scopes(self, feature: str) -> None:
        # Zer0 lends gmail.modify, which covers compose and readonly; a refusal comes from Zer0 itself.
        del feature

    def access_token(self, *, force: bool = False) -> str:
        if not force and self._access and self.clock() < self._expires_at - 60:
            return self._access
        try:
            r = self.http.post(
                self.issuer.rstrip("/") + "/oauth2/token",
                auth=(self.client_id, self.client_secret),
                data={
                    "grant_type": GRANT_TYPE,
                    "subject_token": self.email,
                    "subject_token_type": TYPE_MAILBOX,
                    "requested_token_type": TYPE_ACCESS_TOKEN,
                    "audience": "google",
                    "scope": ZER0_SCOPES,
                },
            )
        except httpx.HTTPError as exc:
            raise GmailTransientError(f"Could not reach Zer0 for Gmail access: {exc.__class__.__name__}") from exc
        try:
            body = r.json()
        except ValueError:
            body = {}
        if r.status_code == 200 and body.get("access_token"):
            self._access = str(body["access_token"])
            self._expires_at = self.clock() + float(body.get("expires_in", 300))
            return self._access
        error = str(body.get("error") or "")
        reason = str(body.get("error_description") or f"HTTP {r.status_code}")
        if r.status_code >= 500 or error == "temporarily_unavailable":
            raise GmailTransientError(f"Zer0 could not get Gmail access right now: {reason}")
        raise GmailAuthError(f"Zer0 did not give Gmail access for {self.email}: {reason}")


def provider_for(email: str, settings, http: httpx.Client) -> Zer0TokenProvider:  # type: ignore[no-untyped-def]
    """The provider for ``email``; GmailNotConfigured when sales0 is not set up to borrow from Zer0."""
    secret = settings.zer0_client_secret.get_secret_value() if settings.zer0_client_secret else ""
    if not (settings.zer0_issuer and settings.zer0_client_id and secret):
        raise GmailNotConfigured(
            "Gmail through Zer0 needs SALES0_ZER0_ISSUER, SALES0_ZER0_CLIENT_ID and SALES0_ZER0_CLIENT_SECRET."
        )
    return Zer0TokenProvider(email, settings.zer0_issuer, settings.zer0_client_id, secret, http)


__all__ = ["SCOPE_COMPOSE", "SCOPE_MODIFY", "SCOPE_READONLY", "Zer0TokenProvider", "provider_for"]
