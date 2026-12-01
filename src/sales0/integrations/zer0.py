"""Zer0 identity (contract v1, docs/zer0-identity.md): RS256 token verification against Zer0's JWKS, and the OIDC
authorization-code exchange used by "Sign in with Google" via Zer0.

* Keys: ``{issuer}/.well-known/openid-configuration`` gives ``jwks_uri`` (and the authorize / token endpoints).
  Discovery + JWKS are cached for at most an hour; a token signed with an unknown ``kid`` triggers ONE refetch
  (at most one such refetch per ``UNKNOWN_KID_REFETCH_S``, so a flood of junk kids cannot hammer Zer0).
* Claims: ``iss`` (exact), ``aud`` (the expected audience), ``exp`` / ``iat`` / ``nbf`` with 60 s skew, a bounded
  lifetime, ``typ`` (identity tokens), ``nonce`` (ID tokens), ``tenant`` (this deployment's tenant).
* Tokens are never logged; only ``sub``, ``tenant`` and the decision are.

Only ``cryptography`` (already a dependency) is used: no JWT library. The HTTP seam is ``HTTP_FACTORY`` (tests put an
``httpx.MockTransport`` fake issuer behind it).
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from sales0.config import Settings
from sales0.logging import get_logger

log = get_logger("sales0.zer0")

AGENT_NAME = "sales0"  # the `aud` of X-Zer0-Identity must equal the agent's own name
IDENTITY_TYP = "zer0-identity"
ROLE_ORDER = {"viewer": 1, "editor": 2, "admin": 3}
SKEW_S = 60
IDENTITY_MAX_LIFETIME_S = 300
ID_TOKEN_MAX_LIFETIME_S = 600
CACHE_TTL_S = 3600
UNKNOWN_KID_REFETCH_S = 30
HTTP_TIMEOUT_S = 10.0
MAX_TOKEN_BYTES = 16 * 1024


class Zer0Error(Exception):
    """A token or exchange failure. ``reason`` is a short machine word, safe to log and show (never the token)."""

    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason
        self.message = message


@dataclass(frozen=True)
class Identity:
    sub: str
    email: str
    name: str
    tenant: str
    roles: tuple[str, ...]
    slack_user_id: str | None = None
    jti: str | None = None
    email_verified: bool | None = None
    claims: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    @property
    def role(self) -> str | None:
        """The highest known role, or None (no access)."""
        known = [r for r in self.roles if r in ROLE_ORDER]
        return max(known, key=ROLE_ORDER.__getitem__) if known else None

    def at_least(self, role: str) -> bool:
        mine = self.role
        return mine is not None and ROLE_ORDER[mine] >= ROLE_ORDER[role]


def has_role(role: str | None, needed: str) -> bool:
    return role in ROLE_ORDER and ROLE_ORDER[role] >= ROLE_ORDER[needed]  # type: ignore[index]


# ---------------------------------------------------------------------------- helpers
def _b64url_decode(part: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))
    except (binascii.Error, ValueError) as exc:
        raise Zer0Error("malformed", "The token is not a valid JWT.") from exc


def _b64url_int(value: Any) -> int:
    if not isinstance(value, str):
        raise ValueError("not a string")
    return int.from_bytes(_b64url_decode(value), "big")


def _parse(token: str) -> tuple[dict[str, Any], dict[str, Any], bytes, bytes]:
    if not isinstance(token, str) or not token or len(token) > MAX_TOKEN_BYTES:
        raise Zer0Error("malformed", "The token is not a valid JWT.")
    parts = token.strip().split(".")
    if len(parts) != 3:
        raise Zer0Error("malformed", "The token is not a valid JWT.")
    try:
        header = json.loads(_b64url_decode(parts[0]))
        claims = json.loads(_b64url_decode(parts[1]))
    except ValueError as exc:
        raise Zer0Error("malformed", "The token is not a valid JWT.") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise Zer0Error("malformed", "The token is not a valid JWT.")
    return header, claims, f"{parts[0]}.{parts[1]}".encode("ascii"), _b64url_decode(parts[2])


def _norm_issuer(value: str) -> str:
    return value.rstrip("/")


def _num(claims: dict[str, Any], name: str, *, required: bool) -> float | None:
    value = claims.get(name)
    if value is None:
        if required:
            raise Zer0Error("claims", f"The token has no {name}.")
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise Zer0Error("claims", f"The token's {name} is not a number.")
    return float(value)


def _public_key(jwk: dict[str, Any]) -> rsa.RSAPublicKey:
    if jwk.get("kty") != "RSA":
        raise ValueError("not an RSA key")
    return rsa.RSAPublicNumbers(_b64url_int(jwk.get("e")), _b64url_int(jwk.get("n"))).public_key()


# ---------------------------------------------------------------------------- client
class Zer0Client:
    """Discovery/JWKS cache + verification + code exchange for one issuer."""

    def __init__(
        self,
        issuer: str,
        *,
        http_factory: Callable[[], httpx.Client] | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        self.issuer = _norm_issuer(issuer)
        self._http_factory = http_factory
        self._now = now or time.time
        self._lock = threading.Lock()
        self._discovery: dict[str, Any] | None = None
        self._keys: dict[str, rsa.RSAPublicKey] = {}
        self._fetched_at: float | None = None
        self._last_unknown_kid_refetch: float | None = None

    # ------------------------------------------------------------------ http
    def _http(self) -> httpx.Client:
        factory = self._http_factory or HTTP_FACTORY
        return factory() if factory else httpx.Client(timeout=HTTP_TIMEOUT_S)

    def _get_json(self, url: str) -> dict[str, Any]:
        try:
            with self._http() as http:
                response = http.get(url, headers={"Accept": "application/json"})
            response.raise_for_status()
            data = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            log.warning("zer0_fetch_failed", url=url, error=type(exc).__name__)
            raise Zer0Error("unavailable", "Zer0 could not be reached to check the sign-in. Try again shortly.") from exc
        if not isinstance(data, dict):
            raise Zer0Error("unavailable", "Zer0 returned an unexpected answer. Try again shortly.")
        return data

    def _refresh(self) -> None:
        """Fetch discovery then the JWKS it points at (caller holds the lock)."""
        discovery = self._get_json(f"{self.issuer}/.well-known/openid-configuration")
        named = discovery.get("issuer")
        if named is not None and _norm_issuer(str(named)) != self.issuer:
            log.warning("zer0_discovery_issuer_mismatch")
            raise Zer0Error("unavailable", "Zer0's discovery document names a different issuer.")
        jwks_uri = discovery.get("jwks_uri") or f"{self.issuer}/.well-known/jwks.json"
        jwks = self._get_json(str(jwks_uri))
        keys: dict[str, rsa.RSAPublicKey] = {}
        for jwk in jwks.get("keys") or []:
            if not isinstance(jwk, dict) or not jwk.get("kid") or jwk.get("use", "sig") != "sig":
                continue
            try:
                keys[str(jwk["kid"])] = _public_key(jwk)
            except (ValueError, TypeError, Zer0Error):
                log.warning("zer0_jwk_skipped", kid=str(jwk.get("kid"))[:64])
        self._discovery, self._keys, self._fetched_at = discovery, keys, self._now()
        log.info("zer0_keys_fetched", keys=len(keys))

    def _stale(self) -> bool:
        return self._fetched_at is None or self._now() - self._fetched_at >= CACHE_TTL_S

    def discovery(self) -> dict[str, Any]:
        with self._lock:
            if self._discovery is None or self._stale():
                self._refresh()
            return dict(self._discovery or {})

    def key_for(self, kid: str) -> rsa.RSAPublicKey:
        with self._lock:
            if self._stale():
                self._refresh()
            key = self._keys.get(kid)
            if key is not None:
                return key
            stamp = self._now()
            recent = self._last_unknown_kid_refetch
            if recent is None or stamp - recent >= UNKNOWN_KID_REFETCH_S:
                self._last_unknown_kid_refetch = stamp
                self._refresh()  # one refetch: Zer0 may have rotated its signing key
                key = self._keys.get(kid)
            if key is None:
                raise Zer0Error("unknown_kid", "The token was signed with a key Zer0 does not publish.")
            return key

    # ------------------------------------------------------------------ verification
    def verify(
        self,
        token: str,
        *,
        audience: str,
        tenant: str,
        typ: str | None = None,
        nonce: str | None = None,
        max_lifetime_s: int = IDENTITY_MAX_LIFETIME_S,
    ) -> Identity:
        header, claims, signing_input, signature = _parse(token)
        if header.get("alg") != "RS256":
            raise Zer0Error("alg", "The token is not signed with RS256.")
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise Zer0Error("malformed", "The token has no key id.")
        key = self.key_for(kid)
        try:
            key.verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        except InvalidSignature as exc:
            raise Zer0Error("signature", "The token's signature is not valid.") from exc

        if _norm_issuer(str(claims.get("iss", ""))) != self.issuer or not claims.get("iss"):
            raise Zer0Error("issuer", "The token was not issued by this deployment's Zer0.")
        aud = claims.get("aud")
        auds = aud if isinstance(aud, list) else [aud]
        if audience not in auds:
            raise Zer0Error("audience", "The token is meant for another agent.")
        now = self._now()
        exp = _num(claims, "exp", required=True)
        iat = _num(claims, "iat", required=True)
        nbf = _num(claims, "nbf", required=False)
        assert exp is not None and iat is not None
        if exp <= now - SKEW_S:
            raise Zer0Error("expired", "The token has expired.")
        if iat > now + SKEW_S or (nbf is not None and nbf > now + SKEW_S):
            raise Zer0Error("not_yet_valid", "The token is not valid yet (check the clocks).")
        if exp - iat > max_lifetime_s:
            raise Zer0Error("lifetime", "The token lives longer than Zer0 tokens may.")
        if typ is not None and claims.get("typ") != typ:
            raise Zer0Error("typ", "The token is not a Zer0 identity token.")
        if nonce is not None:
            got = claims.get("nonce")
            if not isinstance(got, str) or not hmac.compare_digest(got.encode(), nonce.encode()):
                raise Zer0Error("nonce", "The sign-in answer does not belong to this sign-in (nonce mismatch).")
        sub = claims.get("sub")
        if not isinstance(sub, str) or not sub:
            raise Zer0Error("claims", "The token has no subject.")
        token_tenant = claims.get("tenant")
        if token_tenant != tenant:
            raise Zer0Error("tenant", "The token is for another organisation.")
        roles = claims.get("roles") or []
        if not isinstance(roles, list):
            roles = []
        verified = claims.get("email_verified")
        return Identity(
            sub=sub,
            email=str(claims.get("email") or "").strip().lower(),
            name=str(claims.get("name") or "").strip(),
            tenant=str(token_tenant),
            roles=tuple(str(r) for r in roles if isinstance(r, str)),
            slack_user_id=claims.get("slack_user_id") if isinstance(claims.get("slack_user_id"), str) else None,
            jti=claims.get("jti") if isinstance(claims.get("jti"), str) else None,
            email_verified=verified if isinstance(verified, bool) else None,
            claims=claims,
        )

    # ------------------------------------------------------------------ OIDC code flow
    def authorize_url(self, params: dict[str, str]) -> str:
        endpoint = self.discovery().get("authorization_endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            raise Zer0Error("unavailable", "Zer0's discovery document has no authorization endpoint.")
        return str(httpx.URL(endpoint, params=params))

    def exchange_code(self, *, code: str, redirect_uri: str, code_verifier: str, client_id: str, client_secret: str) -> str:
        """POST the code to the token endpoint (client_secret_basic); returns the raw id_token."""
        endpoint = self.discovery().get("token_endpoint")
        if not isinstance(endpoint, str) or not endpoint:
            raise Zer0Error("unavailable", "Zer0's discovery document has no token endpoint.")
        try:
            with self._http() as http:
                response = http.post(
                    endpoint,
                    data={"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri,
                          "code_verifier": code_verifier},
                    auth=(client_id, client_secret),
                    headers={"Accept": "application/json"},
                )
        except httpx.HTTPError as exc:
            log.warning("zer0_token_exchange_unreachable", error=type(exc).__name__)
            raise Zer0Error("exchange", "Zer0 could not be reached to finish the sign-in. Try again.") from exc
        if response.status_code != 200:
            error = ""
            try:
                body = response.json()
                error = str(body.get("error", ""))[:60] if isinstance(body, dict) else ""
            except ValueError:
                pass
            log.warning("zer0_token_exchange_failed", status=response.status_code, error=error)
            raise Zer0Error("exchange", "Zer0 did not accept the sign-in code (it may have expired). Try again.")
        try:
            id_token = response.json().get("id_token")
        except (ValueError, AttributeError) as exc:
            raise Zer0Error("exchange", "Zer0 returned an unexpected answer. Try again.") from exc
        if not isinstance(id_token, str) or not id_token:
            raise Zer0Error("exchange", "Zer0 returned no ID token. Try again.")
        return id_token


# ---------------------------------------------------------------------------- process-wide client
HTTP_FACTORY: Callable[[], httpx.Client] | None = None  # test seam (httpx.MockTransport fake issuer)
_CLIENTS: dict[str, Zer0Client] = {}
_CLIENTS_LOCK = threading.Lock()


def get_client(settings: Settings) -> Zer0Client:
    if not settings.zer0_issuer:
        raise Zer0Error("not_configured", "Zer0 is not configured on this sales0 (SALES0_ZER0_ISSUER).")
    issuer = _norm_issuer(settings.zer0_issuer)
    with _CLIENTS_LOCK:
        client = _CLIENTS.get(issuer)
        if client is None:
            client = _CLIENTS[issuer] = Zer0Client(issuer)
        return client


def reset_clients() -> None:
    with _CLIENTS_LOCK:
        _CLIENTS.clear()


def verify_identity_header(token: str, settings: Settings) -> Identity:
    """Contract A: a verified X-Zer0-Identity for this agent and tenant."""
    return get_client(settings).verify(
        token, audience=AGENT_NAME, tenant=settings.zer0_tenant or "", typ=IDENTITY_TYP,
        max_lifetime_s=IDENTITY_MAX_LIFETIME_S,
    )
